import { useCallback, useEffect, useLayoutEffect, useRef, useState, type DependencyList } from 'react';
import { ApiError, cachedGet, errorMessage, isAbort, peekCache } from '../api/client';
import { ROUTE_LEAVE_EVENT } from './router';
import { useSession } from './session';

export interface AsyncState<T> {
  data: T | undefined;
  error: string | undefined;
  loading: boolean;
  /** Refetch; `silent` keeps the current data on screen (no spinner). */
  reload: (silent?: boolean) => void;
  setData: (fn: T | ((prev: T | undefined) => T | undefined)) => void;
}

/** Runs `fn` whenever deps change; aborts the previous run. */
export function useAsync<T>(fn: (signal: AbortSignal) => Promise<T>, deps: DependencyList, enabled = true, cacheKey?: string): AsyncState<T> {
  const [data, setData] = useState<T | undefined>(() => cacheKey ? peekCache<T>(cacheKey, true) : undefined);
  const [error, setError] = useState<string | undefined>(undefined);
  const [loading, setLoading] = useState<boolean>(enabled && data === undefined);
  const [nonce, setNonce] = useState(0);
  const silentRef = useRef(false);
  const fnRef = useRef(fn);
  fnRef.current = fn;

  useEffect(() => {
    if (!enabled) {
      setLoading(false);
      return;
    }
    const ctl = new AbortController();
    if (!silentRef.current && (!cacheKey || peekCache(cacheKey, true) === undefined)) setLoading(true);
    silentRef.current = false;
    setError(undefined);
    fnRef
      .current(ctl.signal)
      .then((d) => {
        if (!ctl.signal.aborted) {
          setData(d);
          setLoading(false);
        }
      })
      .catch((e) => {
        if (ctl.signal.aborted || isAbort(e)) return;
        if (cacheKey && e instanceof ApiError && [401, 403, 404].includes(e.status)) setData(undefined);
        setError(errorMessage(e));
        setLoading(false);
      });
    return () => ctl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, nonce, enabled, cacheKey]);

  const reload = useCallback((silent = false) => {
    silentRef.current = silent;
    setNonce((n) => n + 1);
  }, []);

  const set = useCallback((v: T | ((prev: T | undefined) => T | undefined)) => {
    setData(v as T | ((prev: T | undefined) => T));
  }, []);

  return { data, error, loading, reload, setData: set };
}

/** Render the cached page on the first frame and revalidate it on every visit. */
export function useCachedPage<T>(path: string): AsyncState<T> {
  return useAsync((signal) => cachedGet<T>(path, signal, true), [], true, path);
}

export function useDebounced<T>(value: T, ms: number): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = window.setTimeout(() => setV(value), ms);
    return () => window.clearTimeout(t);
  }, [value, ms]);
  return v;
}

export function useInterval(fn: () => void, ms: number | null) {
  const ref = useRef(fn);
  ref.current = fn;
  useEffect(() => {
    if (ms == null) return;
    const t = window.setInterval(() => ref.current(), ms);
    return () => window.clearInterval(t);
  }, [ms]);
}

const scrollX = new Map<string, number>();
const pageScroll = new Map<string, number>();

export function useRememberPageScroll(ready: boolean) {
  const { me } = useSession();
  useLayoutEffect(() => {
    if (!ready) return;
    const hash = window.location.hash;
    const key = `${me.id}:${hash}`;
    const saved = pageScroll.get(key);
    let restoring = saved !== undefined;
    const remember = () => {
      if (!restoring && window.location.hash === hash) pageScroll.set(key, Math.max(0, window.scrollY));
    };
    // Let the browser finish its history scroll before restoring the position for this playlist.
    const frame = window.requestAnimationFrame(() => {
      restoring = false;
      if (saved !== undefined && window.location.hash === hash) window.scrollTo(0, saved);
    });
    window.addEventListener('scroll', remember, { passive: true });
    window.addEventListener(ROUTE_LEAVE_EVENT, remember);
    return () => {
      window.cancelAnimationFrame(frame);
      window.removeEventListener('scroll', remember);
      window.removeEventListener(ROUTE_LEAVE_EVENT, remember);
    };
  }, [ready, me.id]);
}

/** Ref for a horizontal row: going to an album and back remounts the row, and the browser only restores
 * the page's vertical scroll. This puts the row back where it was left, per `key`, until a reload. */
export function useRememberScrollX(key: string) {
  return useCallback(
    (el: HTMLElement | null) => {
      if (!el) return;
      const saved = scrollX.get(key);
      if (saved) el.scrollLeft = saved;
      const onScroll = () => scrollX.set(key, el.scrollLeft);
      el.addEventListener('scroll', onScroll, { passive: true });
      return () => el.removeEventListener('scroll', onScroll);
    },
    [key],
  );
}
