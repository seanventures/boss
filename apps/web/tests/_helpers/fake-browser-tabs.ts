/**
 * A fake browser with several console tabs: one BroadcastChannel bus, one Web Locks manager, one
 * clock, and every EventSource any tab opened (lib/live-stream.ts createLiveHub's injections).
 * Messages and lock grants are asynchronous, as in a browser: `await b.run(ms)` delivers them and
 * moves the clock.
 */
import type { EventSourceLike } from "../../lib/console-refresh";
import { createLiveHub, type ChannelLike, type LiveHub, type LocksLike } from "../../lib/live-stream";

export class FakeSource implements EventSourceLike {
  onmessage: ((ev: { data: string; lastEventId?: string }) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  closed = false;
  listeners = new Map<string, ((ev: { data: string }) => void)[]>();
  constructor(readonly url: string, readonly tab: string) {}
  addEventListener(type: string, fn: (ev: { data: string }) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), fn]);
  }
  close() { this.closed = true; }
  emit(type: string) { if (!this.closed) for (const fn of this.listeners.get(type) ?? []) fn({ data: "{}" }); }
  send(row: Record<string, unknown>, id?: string) {
    if (!this.closed) this.onmessage?.({ data: JSON.stringify(row), lastEventId: id ?? String(row.id) });
  }
}

type Waiter = { tab: string; grant: () => Promise<void>; signal?: AbortSignal;
                resolve: (v: unknown) => void; reject: (e: unknown) => void };

export class FakeBrowser {
  now = 0;
  private queue: Array<() => void> = [];
  private timers: { at: number; seq: number; fn: () => void; id: number; tab: string }[] = [];
  private seq = 0;
  readonly opened: FakeSource[] = [];
  private channels = new Map<string, Set<{ ch: ChannelLike & { closed: boolean }; tab: string }>>();
  private locks = new Map<string, { holder: { tab: string; release: () => void } | null; waiters: Waiter[] }>();
  readonly tabs = new Map<string, LiveHub>();
  private dead = new Set<string>();

  /** EventSources open now (what holds a connection). */
  openNow(): FakeSource[] { return this.opened.filter((s) => !s.closed); }
  last(): FakeSource { return this.opened[this.opened.length - 1]; }
  leaderTab(): string | null { const o = this.openNow(); return o.length ? o[0].tab : null; }

  private later(fn: () => void) { this.queue.push(fn); }

  /** Deliver messages and grants, then move the clock `ms`, firing timers in order. */
  async run(ms = 0): Promise<void> {
    const until = this.now + ms;
    for (;;) {
      await this.drain();
      const next = this.timers.filter((t) => t.at <= until).sort((a, b) => a.at - b.at || a.seq - b.seq)[0];
      if (!next) break;
      this.timers = this.timers.filter((t) => t !== next);
      this.now = Math.max(this.now, next.at);
      if (!this.dead.has(next.tab)) next.fn();
    }
    this.now = until;
    await this.drain();
  }

  private async drain() {
    for (let i = 0; i < 50; i += 1) {
      while (this.queue.length) this.queue.shift()!();
      await Promise.resolve();
      await Promise.resolve();
      if (!this.queue.length) {
        await new Promise((r) => setTimeout(r, 0));
        if (!this.queue.length) return;
      }
    }
  }

  private channel(name: string, tab: string): ChannelLike {
    const set = this.channels.get(name) ?? new Set();
    this.channels.set(name, set);
    const ch: ChannelLike & { closed: boolean } = {
      closed: false,
      onmessage: null,
      postMessage: (message) => {
        if (ch.closed || this.dead.has(tab)) return;
        const copy = JSON.parse(JSON.stringify(message));
        for (const other of set) {
          if (other.ch === ch) continue;
          this.later(() => { if (!other.ch.closed && !this.dead.has(other.tab)) other.ch.onmessage?.({ data: copy }); });
        }
      },
      close: () => { ch.closed = true; },
    };
    set.add({ ch, tab });
    return ch;
  }

  private lockManager(tab: string): LocksLike {
    return {
      request: (name, options, grant) => new Promise((resolve, reject) => {
        const lock = this.locks.get(name) ?? { holder: null, waiters: [] };
        this.locks.set(name, lock);
        const w: Waiter = { tab, grant, signal: options.signal, resolve, reject };
        if (options.signal?.aborted) { reject(new Error("AbortError")); return; }
        options.signal?.addEventListener("abort", () => {
          const i = lock.waiters.indexOf(w);
          if (i >= 0) { lock.waiters.splice(i, 1); reject(new Error("AbortError")); }
        });
        lock.waiters.push(w);
        this.later(() => this.pump(name));
      }),
    };
  }

  private pump(name: string) {
    const lock = this.locks.get(name)!;
    if (lock.holder) return;
    const w = lock.waiters.shift();
    if (!w) return;
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      if (lock.holder?.release === release) lock.holder = null;
      w.resolve(undefined);
      this.later(() => this.pump(name));
    };
    lock.holder = { tab: w.tab, release };
    w.grant().then(release, release);
  }

  /** Who holds the lock of `name`. */
  lockHolder(name: string): string | null { return this.locks.get(name)?.holder?.tab ?? null; }

  /** Open a console tab for `scope` (who is signed in). */
  tab(id: string, scope: string | null = "prn_ann", visible = true): LiveHub {
    const hub = createLiveHub({
      open: (url) => { const s = new FakeSource(url, id); this.opened.push(s); return s; },
      setTimer: (fn, ms) => { const t = { at: this.now + ms, seq: this.seq++, fn, id: this.seq, tab: id }; this.timers.push(t); return t.id; },
      clearTimer: (id2) => { this.timers = this.timers.filter((t) => t.id !== id2); },
      every: () => () => {},
      now: () => this.now,
      share: { channel: (name) => this.channel(name, id), locks: this.lockManager(id), tab: id },
      scope,
      visible,
    });
    this.tabs.set(id, hub);
    return hub;
  }

  /** The tab's process ends without a word: its channel, its connection and its locks go. */
  crash(id: string) {
    this.dead.add(id);
    for (const s of this.opened) if (s.tab === id) s.closed = true;
    for (const [name, lock] of this.locks) {
      lock.waiters = lock.waiters.filter((w) => w.tab !== id);
      if (lock.holder?.tab === id) lock.holder.release();
      else this.later(() => this.pump(name));
    }
    this.tabs.delete(id);
  }
}
