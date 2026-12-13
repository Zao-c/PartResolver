import { useEffect, useRef, useState } from "react";
import { api } from "./api";

/*
 * 结果与「提交时快照」成对保存：只有拿到结果的请求号才会写回，
 * 因此界面永远不会把 A 问题的回答标成 B 问题的结果（UX-03）。
 */
interface Posted<T, S> { data: T; snapshot?: S; requestSeq: number }

export function useDemoPost<T, S = Record<string, unknown>>(path: string, acceptBusinessRefusal = false) {
  const active = useRef<AbortController | null>(null);
  const seq = useRef(0);
  const [posted, setPosted] = useState<Posted<T, S> | null>(null);
  const [requestSeq, setRequestSeq] = useState(0);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  useEffect(() => () => { seq.current += 1; active.current?.abort(); }, []);

  async function submit(body: object, snapshot?: S) {
    active.current?.abort();
    const request = new AbortController();
    active.current = request;
    const ticket = seq.current + 1;
    seq.current = ticket;
    setRequestSeq(ticket);
    setError("");
    setLoading(true);
    try {
      const result = await api<T>(path, {}, request.signal, body, acceptBusinessRefusal);
      // 乱序保护：在途请求被新请求取代后，旧响应一律丢弃，不覆盖新结果。
      if (seq.current !== ticket || request.signal.aborted) return undefined;
      setPosted({ data: result, snapshot, requestSeq: ticket });
      return result;
    } catch (failure) {
      if (seq.current === ticket && !request.signal.aborted) {
        setError(failure instanceof Error ? failure.message : "请求失败");
      }
      return undefined;
    } finally {
      if (seq.current === ticket) setLoading(false);
    }
  }
  return { data: posted?.data, snapshot: posted?.snapshot, resultSeq: posted?.requestSeq, requestSeq, error, loading, submit };
}
