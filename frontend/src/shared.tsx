import { createContext, useContext, type ReactNode } from "react";
import { Alert, Button, Spin } from "antd";

export const Principal = createContext("eng:demo");
export const usePrincipal = () => useContext(Principal);

export function LoadState({ loading, error, retry }: { loading?: boolean; error?: Error; retry?: () => void }) {
  if (loading) return <div className="load-state"><Spin /><span>正在读取业务数据</span></div>;
  if (error) return <Alert type="error" showIcon title={error.message}
    action={retry && <Button size="small" onClick={retry}>重试</Button>} />;
  return null;
}

export function Title({ name, description, children }: { name: string; description?: string; children?: ReactNode }) {
  return <div className="page-title"><div><h1>{name}</h1>{description && <p>{description}</p>}</div>{children}</div>;
}
