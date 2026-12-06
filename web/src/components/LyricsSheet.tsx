import { useEffect, useRef, useState } from 'react';
import { api } from '../api/client';
import { useAsync } from '../lib/hooks';
import { seek, toggle, useListen, type ListenTrack } from '../lib/listen';
import { Button, Empty, ErrorState, IconButton, Sheet, Spinner, cx } from './ui';

export function LyricsSheet({ track, duration, preview, onClose }: {
  track: ListenTrack;
  duration: number;
  preview: boolean;
  onClose: () => void;
}) {
  const searchDuration = duration > 0 && duration <= 86400 ? Math.round(duration) || undefined : undefined;
  const res = useAsync((signal) => api.lyrics({
    ref: track.ref, nd_song_id: track.nd_song_id, artist: track.artist, title: track.title, album: track.album,
    duration: searchDuration,
  }, signal), [track.ref, track.nd_song_id, searchDuration]);
  const position = useListen((s) => s.position);
  const playing = useListen((s) => ['playing', 'loading', 'resolving'].includes(s.phase));
  const [following, setFollowing] = useState(true);
  const activeLine = useRef<HTMLButtonElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const lines = preview ? [] : res.data?.lines ?? [];
  const current = lines.findLastIndex((line) => line.at_s <= position);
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
    <Sheet open title="Текст песни" onClose={onClose} footer={
      <div className="flex items-center justify-between gap-2">
        <IconButton icon={playing ? 'pause' : 'play'} label={playing ? 'Пауза' : 'Слушать'} onClick={toggle} />
        {lines.length > 0 && !following && (
          <Button small onClick={() => setFollowing(true)}>К текущей строке</Button>
        )}
        {res.data?.source === 'lrclib' && <span className="text-xs text-muted">LRCLIB</span>}
      </div>
    }>
      <div className="pb-3">
        <p className="text-lg font-semibold leading-tight">{track.title}</p>
        <p className="text-sm text-muted">{track.artist}</p>
      </div>
      {res.loading ? (
        <div className="flex items-center gap-2 py-8 text-muted" role="status"><Spinner /> Ищем текст…</div>
      ) : res.error ? (
        <ErrorState text={res.error} onRetry={() => res.reload()} />
      ) : !res.data ? (
        <Empty icon="note" title="Текст не найден" />
      ) : lines.length > 0 ? (
        <div ref={scroller} tabIndex={0} aria-label="Синхронизированный текст"
          className="max-h-[51dvh] overflow-y-auto overscroll-contain rounded-xl bg-bg/60 px-3 py-2"
          onTouchMove={() => setFollowing(false)}
          onWheel={() => setFollowing(false)}
          onKeyDown={(e) => {
            if (['ArrowDown', 'ArrowUp', 'PageUp', 'PageDown', 'Home', 'End'].includes(e.key)) setFollowing(false);
          }}>
          {lines.map((line, index) => line.text ? (
            <button type="button" key={index} ref={index === current ? activeLine : undefined}
              aria-current={index === current ? 'true' : undefined}
              onClick={() => { seek(line.at_s); setFollowing(true); }}
              className={cx('block w-full rounded-lg px-2 py-2 text-left text-lg leading-relaxed',
                index === current ? 'bg-accent/12 font-bold text-fg' : 'text-muted hover:bg-fg/5')}>
              {line.text}
            </button>
          ) : <div key={index} className="h-3" aria-hidden="true" />)}
        </div>
      ) : (
        <div tabIndex={0} aria-label="Текст песни"
          className="max-h-[51dvh] overflow-y-auto overscroll-contain whitespace-pre-wrap rounded-xl bg-bg/60 px-4 py-3 text-lg leading-relaxed">
          {res.data.text}
        </div>
      )}
    </Sheet>
  );
}
