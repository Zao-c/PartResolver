import { useEffect, useRef, useState } from "react";
import { api } from "./api";

type Posted<T, S> = { data: T; snapshot?: S };
type RequestState<T, S> = {
  posted?: Posted<T, S>;
  phase: "idle" | "loading" | "success" | "error";
  error?: string;
};

export function useDemoPost<T, S = Record<string, unknown>>(path: string, acceptBusinessRefusal = false) {
  const active = useRef<AbortController | null>(null);
  const [state, setState] = useState<RequestState<T, S>>({ phase: "idle" });
  useEffect(() => () => active.current?.abort(), []);

  async function submit(body: object, snapshot?: S) {
    active.current?.abort();
    const request = new AbortController();
    active.current = request;
    setState(previous => ({ posted: previous.posted, phase: "loading" }));
    try {
      const data = await api<T>(path, {}, request.signal, body, acceptBusinessRefusal);
      if (!request.signal.aborted) setState({ posted: { data, snapshot }, phase: "success" });
    } catch (failure) {
      if (!request.signal.aborted) {
        const error = failure instanceof Error ? failure.message : "请求失败";
        setState(previous => ({ posted: previous.posted, phase: "error", error }));
      }
    }
  }

  return {
    data: state.posted?.data, snapshot: state.posted?.snapshot,
    loading: state.phase === "loading", error: state.error, current: state.phase === "success", submit,
  };
}
