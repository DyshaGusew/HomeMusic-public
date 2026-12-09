import { useState } from 'react';
import { api, pagePaths } from '../api/client';
import type { NdHomeOut, NewReleasesOut } from '../api/types';
import { ChartsSection } from '../components/Charts';
import { Icon, type IconName } from '../components/Icon';
import { FavoriteArtistRow, NewReleaseRow } from '../components/NewReleases';
import { TrackRow } from '../components/catalog';
import { WaveCard } from '../components/Wave';
import { WaveHero } from '../components/WaveHero';
import { Button, ErrorState, SectionTitle, Spinner } from '../components/ui';
import { useDesktop } from '../lib/desktop';
import { useHubEvent } from '../lib/events';
import { fmtStamp } from '../lib/format';
import { useCachedPage } from '../lib/hooks';
import { Link } from '../lib/router';
import { useSession } from '../lib/session';
import { attempt } from '../lib/ui';
import { AlbumRow, ArtistRow } from './MediaLibrary';
import { MixCard } from './Mix';

const snow = [
  [9, 2, 4.8, -1.1], [21, 3, 4.4, -2.4], [29, 2, 4.7, -0.5],
  [37, 4, 4.9, -1.8], [46, 2, 4.3, -1.6], [53, 3, 4.8, -2.8],
  [63, 2, 4.6, -0.8], [69, 3, 4.5, -2.2], [78, 4, 4.9, -1.3],
  [86, 2, 4.7, -2.1], [92, 3, 4.4, -0.6],
];

/** «Главная» of the PWA in a plain browser (`STANDALONE`), like the app's: «Микс дня», «Моя волна», shortcuts to
 * the library, «Радиостанции» (a wave by a library artist, liked ones first) and rows of albums Navidrome knows the
 * user plays. Inside the app this is its native home screen. */
export function HomePage() {
  const { me } = useSession();
  const res = useCachedPage<NdHomeOut>(pagePaths.home);
  const releases = useCachedPage<NewReleasesOut>(pagePaths.newReleases);
  const [refreshing, setRefreshing] = useState(false);
  const [showAllTracks, setShowAllTracks] = useState(false);
  const [showCharts, setShowCharts] = useState(false);
  const refresh = async () => {
    setRefreshing(true);
    const updated = await attempt(api.refreshNewReleases);
    if (updated) releases.setData(updated);
    setRefreshing(false);
  };
  useHubEvent('library', () => res.reload(true));
  const d = res.data;
  const newTracks = releases.data?.new_tracks ?? [];
  const desktop = useDesktop();
  const now = new Date();
  return (
    <div className="pb-4">
      <header className="pt-safe relative isolate px-4 pb-1 pt-4">
        <div className="winter-snow pointer-events-none absolute inset-y-0 right-0 -z-10 w-1/2 overflow-hidden" aria-hidden="true">
          {snow.map(([left, size, duration, delay]) => (
            <span key={left} style={{
              left: `${left}%`, width: size, height: size, animationDuration: `${duration}s`, animationDelay: `${delay}s`,
            }} />
          ))}
        </div>
        <h1 className="text-2xl font-bold">
          {greeting(now)}, {me.username}
          <span aria-hidden="true" className="winter-flake ml-2 align-middle text-base">❄︎</span>
        </h1>
      </header>
      {desktop ? (
        <>
          <WaveHero />
          <MixCard />
        </>
      ) : (
        <>
          <MixCard />
          <WaveCard />
        </>
      )}
      <div className="grid grid-cols-2 gap-2 px-4 pt-3">
        <Shortcut to="/liked" icon="heart" title="Понравившиеся" />
        <Shortcut to="/playlists" icon="playlist" title="Плейлисты" />
        <Shortcut to="/artists" icon="user" title="Исполнители" />
        <Shortcut to="/lib/albums" icon="disc" title="Все альбомы" />
      </div>
      <div className="flex items-center justify-between gap-2 px-4 pt-4">
        <span role="status" className="text-xs text-muted">
          {refreshing || releases.loading ? 'Проверяем новинки…'
            : releases.data ? `Проверено ${fmtStamp(releases.data.checked_at)}`
            : releases.error ? 'Не удалось загрузить новинки' : ''}
        </span>
        <Button small variant="ghost" icon="refresh" busy={refreshing} disabled={releases.loading} onClick={refresh}>
          Обновить новинки
        </Button>
      </div>
      {releases.data && (
        <>
          <NewReleaseRow title="Новинки любимых исполнителей" albums={releases.data.favorite_releases} showArtist />
          <FavoriteArtistRow artists={releases.data.favorite_artists} counts={releases.data.favorite_track_counts} />
          {newTracks.length > 0 && (
            <section aria-label="Новые треки">
              <SectionTitle right={newTracks.length > 5 && (
                <Button small variant="ghost" aria-expanded={showAllTracks} onClick={() => setShowAllTracks(!showAllTracks)}>
                  {showAllTracks ? 'Свернуть' : 'Показать все'}
                </Button>
              )}>Новые треки</SectionTitle>
              {(showAllTracks ? newTracks : newTracks.slice(0, 5)).map((track) => (
                <TrackRow key={track.ref} track={track} queue={newTracks} />
              ))}
            </section>
          )}
        </>
      )}
      <div className="px-4 pt-4">
        <button type="button" className="flex min-h-12 w-full items-center justify-between rounded-lg bg-raised px-3 text-sm font-semibold transition hover:bg-hover"
          aria-expanded={showCharts}
          aria-controls="home-charts" onClick={() => setShowCharts((open) => !open)}>
          Чарты и жанры
          <Icon name="down" size={20} className={showCharts ? 'rotate-180' : undefined} />
        </button>
      </div>
      <div id="home-charts" hidden={!showCharts}>
        {showCharts && <ChartsSection showStatus />}
      </div>

      {res.loading && !d ? (
        <div className="flex justify-center py-10">
          <Spinner className="text-accent" />
        </div>
      ) : res.error && !d ? (
        <ErrorState text={res.error} onRetry={() => res.reload()} />
      ) : d ? (
        <>
          {d.radio.length > 0 && (
            <section aria-label="Радиостанции">
              <SectionTitle right={<Link to="/artists" className="text-sm text-muted hover:text-fg">Все</Link>}>Радиостанции</SectionTitle>
              <ArtistRow artists={d.radio} rowKey="home:radio" radio />
            </section>
          )}
          <AlbumRow title="Недавно слушали" albums={d.recent} rowKey="home:recent" />
          <AlbumRow title="Часто слушаете" albums={d.frequent} rowKey="home:frequent" />
          <AlbumRow title="Понравившиеся альбомы" albums={d.starred} rowKey="home:starred" more="/liked" />
          <AlbumRow title="Новое в библиотеке" albums={d.newest} rowKey="home:newest" more="/lib/albums" />
        </>
      ) : null}
    </div>
  );
}

function greeting(now: Date): string {
  const h = now.getHours();
  return h < 5 ? 'Доброй ночи' : h < 12 ? 'Доброе утро' : h < 18 ? 'Добрый день' : 'Добрый вечер';
}

function Shortcut({ to, icon, title }: { to: string; icon: IconName; title: string }) {
  return (
    <Link to={to} className="flex min-h-14 items-center gap-2.5 rounded-lg bg-raised px-3 py-2 text-sm font-semibold transition hover:bg-hover">
      <Icon name={icon} size={20} className="shrink-0 text-accent" />
      <span className="truncate">{title}</span>
    </Link>
  );
}
