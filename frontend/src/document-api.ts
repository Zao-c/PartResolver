import { api } from "./api";

export type ImportedVersion = {
  document_id: string; title: string; version_id: string; edition: string; sha256: string;
  filename: string; page_count: number; job_id: string; status: "queued" | "running" | "succeeded" | "failed";
  attempts: number; updated_at: string; error_code: string | null; duplicate?: boolean;
};
export type ParsedRow = {
  row_id: string; position: string; part_number: string; quantity: number | null;
  description: string; pdf_page: number; pdf_sha256: string; row_bbox: [number, number, number, number];
};
export type ParsedPage = { page: number; status: string; rows: number; rotation: number; width: number; height: number };
export type DocumentDetail = ImportedVersion & {
  versions: ImportedVersion[];
  result: { pages: ParsedPage[]; rows: ParsedRow[] } | null;
};
export const states = { queued: "排队中", running: "解析中", succeeded: "待人工核对", failed: "解析失败" };
export const parseErrors: Record<string, string> = {
  no_text_layer: "PDF 没有可抽取的文字层，需要 OCR 或人工核对。",
  no_bom_candidates: "没有找到符合当前模板的 BOM 行，请核对表头与版式。",
  interrupted: "上次解析因服务退出中断，可重新解析。",
  row_limit: "候选行数超过本地导入上限。",
  source_changed: "原文件校验失败，无法继续。",
  parse_error: "处理 PDF 时出现错误，可重试。",
};
export function documentPath(item: Pick<ImportedVersion, "document_id" | "version_id">) {
  return "product/documents/" + encodeURIComponent(item.document_id) + "/versions/" + encodeURIComponent(item.version_id);
}
export function documentUrl(item: ImportedVersion) {
  return "/" + documentPath(item).replace("product/", "");
}
export function bomUrl(item: ImportedVersion) {
  return "/bom?" + new URLSearchParams({ document: item.document_id, version: item.version_id });
}
export async function uploadDocument(principal: string, title: string, edition: string, file: File) {
  const form = new FormData();
  form.set("title", title); form.set("edition", edition); form.set("file", file);
  return api<ImportedVersion>("product/documents", { principal }, undefined, form);
}
