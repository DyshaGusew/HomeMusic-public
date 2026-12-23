import { useEffect, useState } from 'react';
import { api } from '../api/client';
import type { AlbumOut, ArtistPageOut, TrackOut } from '../api/types';
import { ArtistLikedTracks } from '../components/ArtistLikedTracks';
import { ReleaseCard, TrackRow } from '../components/catalog';
import { LikeButton } from '../components/LikeButton';
import { NewReleaseRow } from '../components/NewReleases';
import { Button, Cover, ErrorState, IconButton, Loading, SectionTitle } from '../components/ui';
import { startDownload } from '../lib/actions';
import { useAsync } from '../lib/hooks';
import { playList } from '../lib/player';
import { goBack } from '../lib/router';
import { plural } from '../lib/format';
import { confirmDialog } from '../lib/ui';
import { canWave, seedKey, startWave, useWave } from '../lib/wave';

export function ArtistPage({ refId }: { refId: string }) {
  const res = useAsync((s) => api.artist(refId, s), [refId]);
  const [busyRef, setBusyRef] = useState<string | null>(null);
  const [allBusy, setAllBusy] = useState(false);
  const wave = useWave();

  if (res.loading)
    return (
      <>
        <TopBar />
        <Loading />
      </>
    );
  if (res.error || !res.data)
    return (
      <>
        <TopBar />
        <ErrorState text={res.error ?? 'Исполнитель не найден'} onRetry={() => res.reload()} />
      </>
    );

  const { artist, albums, singles, compilations } = res.data;

  const downloadRelease = async (a: AlbumOut) => {
    setBusyRef(a.ref);
    await startDownload({ album_ref: a.ref });
    setBusyRef(null);
  };

  const downloadAll = async () => {
    const missing = (xs: AlbumOut[]) => xs.filter((a) => a.owned_status !== 'full');
    const base = [...missing(albums), ...missing(singles)];
    const tracks = base.reduce((n, a) => n + Math.max(0, (a.nb_tracks ?? 0) - (a.owned_count ?? 0)), 0);
    const comp = missing(compilations).length;
    if (!base.length && !comp) {
      await confirmDialog({ title: 'Всё уже есть', body: 'Все альбомы и синглы этого исполнителя уже в библиотеке.', okLabel: 'Понятно', cancelLabel: 'Закрыть' });
      return;
    }
    const body =
      `Будет скачано релизов: ${base.length} (альбомы, синглы и EP)` +
      (tracks ? `, примерно ${tracks} ${plural(tracks, ['трек', 'трека', 'треков'])}` : '') +
      '.\nУже скачанные треки пропускаются.' +
      (comp ? `\nСборники (${comp}) не включаются.` : '');
    const ok = await confirmDialog({ title: `Скачать всю дискографию ${artist.name}?`, body, okLabel: 'Скачать' });
    if (!ok) return;
    setAllBusy(true);
    await startDownload({ artist_ref: artist.ref, record_types: ['album', 'single', 'ep'] });
    setAllBusy(false);
    res.reload(true);
  };

  const groups: Array<[string, AlbumOut[]]> = [
    ['Альбомы', albums],
    ['Синглы и EP', singles],
    ['Сборники', compilations],
  ];

  return (
    <div>
      <div className="relative">
        <div className="absolute inset-0 overflow-hidden">
          {artist.picture_url && <img src={artist.picture_url} alt="" className="h-full w-full scale-110 object-cover opacity-35 blur-2xl" referrerPolicy="no-referrer" />}
          <div className="absolute inset-0 bg-gradient-to-b from-transparent via-bg/60 to-bg" />
        </div>
        <TopBar overlay />
        <div className="relative flex flex-col items-center px-4 pb-4 pt-2 text-center">
          <Cover src={artist.picture_url} size={176} round icon="user" alt={artist.name} className="shadow-2xl" />
          <h1 className="mt-4 text-3xl font-extrabold leading-tight">{artist.name}</h1>
          <LikeButton targetType="artist" refId={artist.ref} title={artist.name} size={24} data={{ name: artist.name }} />
          <p className="mt-1 text-sm text-muted">
            {[artist.nb_fans ? `${artist.nb_fans.toLocaleString('ru-RU')} ${plural(artist.nb_fans, ['поклонник', 'поклонника', 'поклонников'])}` : null, `${albums.length + singles.length + compilations.length} релизов`]
              .filter(Boolean)
              .join(' · ')}
          </p>
          {canWave() && <Button icon="wave" className="mt-4" busy={wave.starting === seedKey({ artist_ref: artist.ref })} onClick={() => void startWave({ artist_ref: artist.ref }, 'artist_page')}>Волна по исполнителю</Button>}
          <Button variant="primary" icon="download" className="mt-4" busy={allBusy} onClick={downloadAll}>
            Скачать всю дискографию
          </Button>
        </div>
      </div>

      <ArtistLikedTracks key={artist.ref} name={artist.name} artistRef={artist.ref} />
      <NewReleaseRow albums={res.data.new_releases ?? []} />

      <PopularTracks key={artist.ref} page={res.data} />

      {groups.map(([title, list]) =>
        list.length ? (
          <section key={title} aria-label={title}>
            <SectionTitle>
              {title} <span className="text-base font-normal text-dim">{list.length}</span>
            </SectionTitle>
            <div className="grid grid-cols-2 gap-x-4 gap-y-5 px-4 min-[520px]:grid-cols-3">
              {list.map((a) => (
                <ReleaseCard key={a.ref} album={a} onDownload={() => downloadRelease(a)} busy={busyRef === a.ref} />
              ))}
            </div>
          </section>
        ) : null,
      )}
    </div>
  );
}

const STEP = 10;

function appendTracks(previous: TrackOut[], incoming: TrackOut[]) {
  const refs = new Set(previous.map((t) => t.ref));
  const codes = new Set(previous.map((t) => t.isrc).filter(Boolean));
  return previous.concat(incoming.filter((t) => {
    if (refs.has(t.ref) || (t.isrc && codes.has(t.isrc))) return false;
    refs.add(t.ref);
    if (t.isrc) codes.add(t.isrc);
    return true;
  }));
}

function PopularTracks({ page }: { page: ArtistPageOut }) {
  const [tracks, setTracks] = useState(page.top_tracks);
  const [cursor, setCursor] = useState(page.tracks_cursor);
  const [limit, setLimit] = useState(STEP);
  const [failed, setFailed] = useState(false);
  const [scanned, setScanned] = useState(0);
  const loading = !!cursor && tracks.length < limit && !failed && scanned < 3;

  useEffect(() => {
    if (!loading || !cursor) return;
    const ctl = new AbortController();
    api.artistTracks(page.artist.ref, cursor, ctl.signal).then(
      (next) => {
        if (ctl.signal.aborted) return;
        setTracks((old) => appendTracks(old, next.tracks));
        setScanned((n) => n + 1);
        setCursor(next.cursor === cursor ? null : next.cursor);
      },
      () => { if (!ctl.signal.aborted) setFailed(true); },
    );
    return () => ctl.abort();
  }, [page.artist.ref, cursor, loading]);

  if (!tracks.length && !cursor) return null;
  const visible = tracks.slice(0, limit);
  return (
    <section aria-label="Популярные треки">
      <SectionTitle>Популярные треки</SectionTitle>
      {visible.map((t, i) => (
        <TrackRow key={t.ref} track={t} number={i + 1} showAlbum queue={tracks}
          onPlay={() => playList(tracks.filter((x) => x.owned), (x) => x.nd_song_id, t)} />
      ))}
      <div className="flex items-center px-4 pt-1">
        {(cursor || tracks.length > limit) && (
          <Button small variant="ghost" busy={loading} onClick={() => {
            setScanned(0);
            if (failed) setFailed(false);
            else if (tracks.length >= limit) setLimit((n) => n + STEP);
          }}>{failed ? 'Повторить загрузку' : 'Показать ещё'}</Button>
        )}
        {limit > STEP && (
          <Button small variant="ghost" onClick={() => { setLimit(STEP); setScanned(0); setFailed(false); }}>Свернуть</Button>
        )}
      </div>
    </section>
  );
}

function TopBar({ overlay }: { overlay?: boolean }) {
  return (
    <div className={`pt-safe ${overlay ? 'relative' : 'sticky top-0 z-20 bg-bg/90'} flex h-14 items-center px-2`}>
      <IconButton icon="back" label="Назад" onClick={() => goBack('/search')} className="bg-black/30 !text-white" />
    </div>
  );
}
