import { useEffect, useRef, useState } from 'react';
import { api } from '../api/client';
import { useAsync } from '../lib/hooks';
import { seek, toggle, useListen, type ListenState } from '../lib/listen';
import { Button, Empty, ErrorState, IconButton, Sheet, Spinner, cx } from './ui';

export function LyricsSheet({ track, onClose }: {
  track: { ref?: string | null; nd_song_id?: string | null; artist: string; title: string; album?: string; duration_s?: number | null };
  onClose: () => void;
}) {
  const isCurrent = (s: ListenState) => !!s.track && (
    (!!track.ref && s.track.ref === track.ref)
    || (!!track.nd_song_id && (s.info?.nd_song_id ?? s.track.nd_song_id) === track.nd_song_id)
  );
  const currentTrack = useListen(isCurrent);
  const preview = useListen((s) => isCurrent(s) && s.info?.kind === 'preview');
  const duration = useListen((s) => track.duration_s || (isCurrent(s) && s.info?.kind !== 'preview' ? s.duration : 0));
  const searchDuration = duration > 0 && duration <= 86400 ? Math.round(duration) || undefined : undefined;
  const res = useAsync((signal) => api.lyrics({
    ref: track.ref, nd_song_id: track.nd_song_id, artist: track.artist, title: track.title, album: track.album,
    duration: searchDuration,
  }, signal), [track.ref, track.nd_song_id, track.artist, track.title, track.album, searchDuration]);
  const position = useListen((s) => isCurrent(s) ? s.position : 0);
  const playing = useListen((s) => isCurrent(s) && ['playing', 'loading', 'resolving'].includes(s.phase));
  const [following, setFollowing] = useState(true);
  const activeLine = useRef<HTMLButtonElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const lines = currentTrack && !preview ? res.data?.lines ?? [] : [];
  const current = lines.findLastIndex((line) => line.at_s <= position);
  const canFollow = current >= 0;
  useEffect(() => {
    if (!following || !scroller.current || !activeLine.current) return;
    const box = scroller.current;
    const line = activeLine.current;
    const top = box.scrollTop + line.getBoundingClientRect().top - box.getBoundingClientRect().top;
    box.scrollTo({
      top: Math.max(0, top - (box.clientHeight - line.offsetHeight) / 2),
      behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth',
    });
  }, [following, current, res.data]);

  return (
    <Sheet open title={track.title} description={track.artist} onClose={onClose}
      className="sm:max-w-xl"
      bodyClassName="flex flex-col overflow-hidden"
      footer={(currentTrack || res.data?.source === 'lrclib') ? (
      <div className="flex min-h-11 items-center gap-3">
        {currentTrack && <IconButton icon={playing ? 'pause' : 'play'} label={playing ? 'Пауза' : 'Слушать'}
          onClick={toggle} filled className="h-11 w-11 rounded-full bg-accent/12 !text-accent hover:bg-accent/20" />}
        {canFollow && !following && (
          <Button small variant="ghost" onClick={() => setFollowing(true)}>К текущей строке</Button>
        )}
        {res.data?.source === 'lrclib' && <span className="ml-auto text-xs text-muted">LRCLIB</span>}
      </div>
    ) : undefined}>
      {res.loading ? (
        <div className="flex min-h-40 items-center justify-center gap-2 px-5 text-muted" role="status"><Spinner /> Ищем текст…</div>
      ) : res.error ? (
        <ErrorState text={res.error} onRetry={() => res.reload()} />
      ) : !res.data ? (
        <Empty icon="note" title="Текст не найден" />
      ) : lines.length > 0 ? (
        <div ref={scroller} tabIndex={0} aria-label="Синхронизированный текст"
          className="max-h-[65dvh] min-h-0 overflow-y-auto overscroll-contain px-4 pb-8 pt-5 sm:px-7"
          onTouchMove={() => setFollowing(false)}
          onWheel={() => setFollowing(false)}
          onKeyDown={(e) => {
            if (['ArrowDown', 'ArrowUp', 'PageUp', 'PageDown', 'Home', 'End'].includes(e.key)) setFollowing(false);
          }}>
          {lines.map((line, index) => line.text ? (
            <button type="button" key={index} ref={index === current ? activeLine : undefined}
              aria-current={index === current ? 'true' : undefined}
              onClick={() => { seek(line.at_s); setFollowing(true); }}
              className={cx('block min-h-12 w-full rounded-r-xl border-l-2 px-3 py-2.5 text-left text-[clamp(1.25rem,4.6vw,1.65rem)] font-semibold leading-snug tracking-tight motion-safe:transition-colors',
                index === current ? 'border-accent bg-accent/10 text-fg' : 'border-transparent text-muted hover:bg-fg/5 hover:text-fg')}>
              {line.text}
            </button>
          ) : <div key={index} className="h-3" aria-hidden="true" />)}
        </div>
      ) : (
        <div tabIndex={0} aria-label="Текст песни"
          className="max-h-[65dvh] min-h-0 overflow-y-auto overscroll-contain px-5 py-5 sm:px-8">
          <p className="max-w-prose whitespace-pre-wrap text-[clamp(1.125rem,4vw,1.35rem)] leading-[1.65]">{res.data.text}</p>
        </div>
      )}
    </Sheet>
  );
}
