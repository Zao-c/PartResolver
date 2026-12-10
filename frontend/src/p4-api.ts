import { useEffect, useRef, useState } from "react";
import { api } from "./api";

export function useDemoPost<T>(path: string, acceptBusinessRefusal = false) {
  const active = useRef<AbortController | null>(null);
  const [data, setData] = useState<T>();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  useEffect(() => () => active.current?.abort(), []);

  async function submit(body: object) {
    active.current?.abort();
    const request = new AbortController();
    active.current = request;
    setData(undefined);
    setError("");
    setLoading(true);
    try {
      const result = await api<T>(path, {}, request.signal, body, acceptBusinessRefusal);
      if (!request.signal.aborted) setData(result);
    } catch (failure) {
      if (!request.signal.aborted) setError(failure instanceof Error ? failure.message : "请求失败");
    } finally {
      if (!request.signal.aborted) setLoading(false);
    }
  }
  return { data, error, loading, submit };
}
