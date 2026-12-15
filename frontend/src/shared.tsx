import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { Alert, Button, Spin } from "antd";
import { Link } from "react-router-dom";

export const Principal = createContext("eng:demo");
export const usePrincipal = () => useContext(Principal);

export function LoadState({ loading, refreshing, error, retry }: {
  loading?: boolean; refreshing?: boolean; error?: Error; retry?: () => void;
}) {
  if (loading) return <div className="load-state" role="status"><Spin /><span>正在读取业务数据</span></div>;
  if (refreshing) return <p className="meta" role="status">正在更新业务数据…</p>;
  if (error) return <Alert type="error" showIcon title={error.message}
    action={retry && <Button size="small" onClick={retry}>重试</Button>} />;
  return null;
}

// Readiness is a *contract*, not a vibe: /api/ready answers {ok, mode, checks,
// reasons?} and returns 503 when a required directory is missing. api() throws
// away that body (it only keeps body.error), which is exactly the structured
// reason the page must show, so the probe reads the endpoint directly.
export type ReadyCheck = { check: string; ok: boolean; detail: string };
export type Readiness = {
  ok: boolean; mode?: string; checks?: ReadyCheck[]; reasons?: string[]; unreachable?: boolean;
};
export function modeLabel(mode?: string) {
  if (mode === "authorized") return "受控目录模式";
  if (mode === "public") return "公开合成模式";
  return "未知模式";
}
export async function probeReady(signal?: AbortSignal): Promise<Readiness> {
  try {
    const response = await fetch("/api/ready", { signal, cache: "no-store" });
    const body = await response.json() as Readiness;
    return { ok: body.ok === true, mode: body.mode, checks: body.checks || [], reasons: body.reasons || [] };
  } catch (failure) {
    if ((failure as Error).name === "AbortError") throw failure;
    return { ok: false, unreachable: true, reasons: ["无法连接本地服务，请确认后端已启动"] };
  }
}
export function useReadiness() {
  const [state, setState] = useState<{ readiness?: Readiness; loading: boolean }>({ loading: true });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setState({ loading: true });
    probeReady(controller.signal).then(
      readiness => { if (!controller.signal.aborted) setState({ loading: false, readiness }); },
      () => { if (!controller.signal.aborted) setState({ loading: false, readiness: { ok: false, unreachable: true } }); },
    );
    return () => controller.abort();
  }, [attempt]);
  return { ...state, retry: () => setAttempt(value => value + 1) };
}

// The structured "missing catalogue" panel: it names the mode, lists the failed
// probes, offers a retry and -- because a missing controlled directory does not
// disable the synthetic modules -- links straight to the entries that still work.
export function ReadinessNotice({ readiness, reasons, onRetry, note }: {
  readiness?: Readiness; reasons?: string[]; onRetry?: () => void; note?: string;
}) {
  const problems = Array.from(new Set([
    ...(reasons || []),
    ...((readiness?.checks || []).filter(check => !check.ok).map(check => check.detail)),
  ].filter(Boolean)));
  if (!problems.length) return null;
  return <section role="status" aria-live="polite"
    style={{ border: "1px solid #fbbf24", background: "#fffbeb", borderRadius: 4,
      padding: "10px 12px", display: "grid", gap: 6, marginBottom: 12 }}>
    <strong>备件目录未就绪，查询与示例已暂停</strong>
    <span style={{ fontSize: 12 }}>当前运行模式：{modeLabel(readiness?.mode)}。以下合成模块不依赖受控目录，可以继续使用。</span>
    <ul style={{ margin: 0, paddingInlineStart: 18, fontSize: 12 }}>
      {problems.map(problem => <li key={problem}>{problem}</li>)}
    </ul>
    <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>
      {onRetry && <Button size="small" onClick={onRetry}>重试目录检查</Button>}
      <Link to="/controlled-questions">前往受控问数</Link>
      <Link to="/documents">前往文档导入</Link>
      {note && <span style={{ fontSize: 12, color: "#92400e" }}>{note}</span>}
    </div>
  </section>;
}

export function Title({ name, description, children }: { name: string; description?: string; children?: ReactNode }) {
  return <div className="page-title"><div><h1>{name}</h1>{description && <p>{description}</p>}</div>{children}</div>;
}
