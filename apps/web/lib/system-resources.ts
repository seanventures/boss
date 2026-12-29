/**
 * Admission control (back-pressure), as the console reads it: GET /v1/system/resources through
 * the console's /api/system-resources. Memory, swap, disk (when the API reports it), the builds
 * and previews running, the level (ok / elevated / critical), what BOSS's admission control does
 * at that level and what a person can do.
 *
 * GUARDS. Every field is read by its type, never with `??` on a string: the API answers "" for
 * a missing sentence, and `"" ?? x` is "" (a guard that never fires). A field that is absent or
 * of the wrong type is null, and the view leaves that line out rather than inventing a number.
 */

export type PressureLevel = "ok" | "elevated" | "critical";

export type ResourcesView = {
  level: PressureLevel;
  /** The level admission acts on (memory only); the overall level can be higher on findings. */
  admission: PressureLevel;
  /** Out of memory: even a lone build waits (below critical, one may start alone). */
  oom: boolean;
  reasons: string[];
  /** What admission control does now, in the API's words. */
  does: string | null;
  /** What a person can do, or null when nothing is needed. */
  todo: string | null;
  /** The refusal a new build or preview gets at critical. */
  refusal: string | null;
  memory: { totalMb: number; availableMb: number } | null;
  swap: { totalMb: number; usedMb: number } | null;
  disk: { freeGb: number; usedPct: number | null; totalGb: number | null } | null;
  builds: number;
  previews: number;
};

const LEVELS: PressureLevel[] = ["ok", "elevated", "critical"];

function num(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}
function words(v: unknown): string | null {
  return typeof v === "string" && v.trim() !== "" ? v.trim() : null;
}
function level(v: unknown): PressureLevel | null {
  return typeof v === "string" && (LEVELS as string[]).includes(v) ? (v as PressureLevel) : null;
}
function obj(v: unknown): Record<string, unknown> | null {
  return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

/** The wire, read; null when it is not a resources reading at all. */
export function parseResources(wire: unknown): ResourcesView | null {
  const w = obj(wire);
  const lvl = level(w?.level);
  if (!w || !lvl) return null;
  const machine = obj(w.machine) ?? {};
  const total = num(machine.MemTotal);
  const avail = num(machine.MemAvailable);
  const swapTotal = num(machine.SwapTotal);
  const swapFree = num(machine.SwapFree);
  const adm = obj(w.admission) ?? {};
  const work = obj(w.work) ?? {};
  // Disk is added by the installer-sizing work (0b-B); read it in either of its likely shapes.
  const d = obj(w.disk);
  const freeGb = num(d?.free_gb) ?? (num(d?.free_mb) !== null ? num(d?.free_mb)! / 1024 : null);
  const totalGb = num(d?.total_gb) ?? (num(d?.total_mb) !== null ? num(d?.total_mb)! / 1024 : null);
  const usedPct = num(d?.used_pct) ?? (freeGb !== null && totalGb ? 100 * (1 - freeGb / totalGb) : null);
  return {
    level: lvl,
    admission: level(adm.level) ?? lvl,
    oom: adm.oom === true,
    reasons: Array.isArray(w.reasons) ? w.reasons.filter((r): r is string => typeof r === "string" && r !== "") : [],
    does: words(adm.does),
    todo: words(w.todo),
    refusal: words(adm.refusal),
    memory: total !== null && total > 0 && avail !== null ? { totalMb: total, availableMb: avail } : null,
    swap: swapTotal !== null && swapTotal > 0 && swapFree !== null
      ? { totalMb: swapTotal, usedMb: Math.max(0, swapTotal - swapFree) } : null,
    disk: freeGb !== null ? { freeGb, usedPct, totalGb } : null,
    builds: Math.max(0, num(work.builds) ?? 0),
    previews: Math.max(0, num(work.previews) ?? 0),
  };
}

export function gb(mb: number): string {
  return `${(mb / 1024).toFixed(1)} GB`;
}

export function levelTone(l: PressureLevel): "green" | "amber" | "red" {
  return l === "critical" ? "red" : l === "elevated" ? "amber" : "green";
}

export function levelWord(l: PressureLevel): string {
  return l === "critical" ? "Critical" : l === "elevated" ? "Elevated" : "OK";
}

const n = (count: number, word: string) => `${count} ${word}${count === 1 ? "" : "s"}`;

/** "2 builds · 1 preview". */
export function workWords(v: ResourcesView): string {
  return `${n(v.builds, "build")} · ${n(v.previews, "preview")}`;
}

/** The chip's few words: "Memory ok · 2 builds · 1 preview", "Holding new builds: memory critical". */
export function chipWords(v: ResourcesView): string {
  if (v.admission === "critical" && v.oom) return "Holding every new build: out of memory";
  if (v.admission === "critical") return "Holding new builds: memory critical";
  if (v.admission === "elevated") return "One build at a time: memory elevated";
  return `Memory ${levelWord(v.level).toLowerCase()} · ${workWords(v)}`;
}

/** Every reading as lines, for a tooltip. */
export function resourceLines(v: ResourcesView): string[] {
  const out: string[] = [];
  if (v.memory) out.push(`Memory: ${gb(v.memory.availableMb)} free of ${gb(v.memory.totalMb)}`);
  if (v.swap) out.push(`Swap: ${gb(v.swap.usedMb)} used of ${gb(v.swap.totalMb)}`);
  if (v.disk) out.push(`Disk: ${v.disk.freeGb.toFixed(1)} GB free${v.disk.usedPct !== null ? ` (${Math.round(v.disk.usedPct)}% used)` : ""}`);
  out.push(`Running: ${workWords(v)}`);
  if (v.does) out.push(v.does);
  if (v.todo) out.push(`What to do: ${v.todo}`);
  return out;
}
