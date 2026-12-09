/**
 * A COUNT IS SAID ONLY ONCE ITS LIST HAS ANSWERED (UI re-walk 4, R4-5).
 *
 * "0 commits" beside the commits skeleton, "All 0 · Running 0 · … · Failed 0" for the five seconds
 * the runs read took (the operator's original screenshot), "From BOSS · 0 to add" beside
 * "Loading…": a count drawn from the empty list a screen starts with reads as a fact — "nothing
 * here" — when the truth is "not read yet". Every count of a list that loads goes through here:
 * nothing until the first answer, the real number after it.
 *
 * tests/a-count-waits-for-its-list.test.tsx holds the screens to it.
 */

/** The number to show, or null while the list has not answered once. */
export function loadedCount(n: number | null | undefined, loaded: boolean): number | null {
  if (!loaded || n === null || n === undefined || !Number.isFinite(n)) return null;
  return n;
}

/** "5 commits" / "1 commit", or "" before the first answer. */
export function loadedCountWords(n: number | null | undefined, loaded: boolean,
                                 one: string, many: string = `${one}s`): string {
  const c = loadedCount(n, loaded);
  return c === null ? "" : `${c} ${c === 1 ? one : many}`;
}
