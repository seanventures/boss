"use client";
import { useEffect, useState } from "react";

/** Whole seconds since `on` became true (0 while off): one clock for every count on the card —
 *  Helm's reading and Start's press. */
export function useSecondsWhile(on: boolean): number {
  const [secs, setSecs] = useState(0);
  useEffect(() => {
    setSecs(0);
    if (!on) return undefined;
    const t0 = Date.now();
    const id = setInterval(() => setSecs(Math.floor((Date.now() - t0) / 1000)), 1000);
    return () => clearInterval(id);
  }, [on]);
  return secs;
}
