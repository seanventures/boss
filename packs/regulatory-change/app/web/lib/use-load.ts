import { useCallback, useEffect, useRef, useState } from "react";

export type Loaded<T> =
  | { state: "loading" }
  | { state: "error"; message: string }
  | { state: "ready"; data: T };

/** Load once per `key`; `reload()` re-runs it. A stale answer never overwrites a newer one. */
export function useLoad<T>(load: () => Promise<T>, key: string): Loaded<T> & { reload: () => void } {
  const [value, setValue] = useState<Loaded<T>>({ state: "loading" });
  const seq = useRef(0);
  const run = useCallback(() => {
    const mine = ++seq.current;
    setValue((v) => (v.state === "ready" ? v : { state: "loading" }));
    load().then(
      (data) => { if (mine === seq.current) setValue({ state: "ready", data }); },
      (err: unknown) => { if (mine === seq.current) setValue({ state: "error", message: err instanceof Error ? err.message : String(err) }); },
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  useEffect(run, [run]);
  return { ...value, reload: run };
}
