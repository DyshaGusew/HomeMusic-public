import { useEffect, useState } from 'react';
import { api } from '../api/client';
import { useHubEvent } from '../lib/events';
import { useAsync } from '../lib/hooks';
import { playAll, TrackRow } from './catalog';
import { Button, ErrorState, SectionTitle } from './ui';

const PREVIEW_COUNT = 5;

export function ArtistLikedTracks({ name, artistRef, ndArtistId }: {
  name: string;
  artistRef?: string;
  ndArtistId?: string;
}) {
  const res = useAsync(
    (signal) => api.artistLiked(name, { artist_ref: artistRef, nd_artist_id: ndArtistId }, signal),
    [name, artistRef, ndArtistId],
  );
  const [expanded, setExpanded] = useState(false);
  useHubEvent('library', () => res.reload(true));
  useHubEvent('import', () => res.reload(true));
  useHubEvent('reconnect', () => res.reload(true));
  useEffect(() => {
    const changed = () => res.reload(true);
    window.addEventListener('hm:hub-favorite', changed);
    return () => window.removeEventListener('hm:hub-favorite', changed);
  }, [res.reload]);

  const tracks = res.data?.songs ?? [];
  if (!tracks.length && !res.error) return null;
  return (
    <section aria-label="Понравившиеся треки">
      <SectionTitle>
        Понравившиеся треки <span className="text-base font-normal text-dim">{tracks.length || null}</span>
      </SectionTitle>
      {res.error ? <ErrorState text={res.error} onRetry={() => res.reload()} /> : (
        <>
          <div className="px-4 pb-2">
            <Button icon="play" variant="primary" onClick={() => playAll(tracks, { shuffle: false, allowSmart: false })}>
              Слушать понравившиеся
            </Button>
          </div>
          <ul>
            {(expanded ? tracks : tracks.slice(0, PREVIEW_COUNT)).map((track, i) => (
              <li key={`${track.ref}:${track.nd_song_id ?? i}`}>
                <TrackRow track={track} queue={tracks} link={false} showAlbum />
              </li>
            ))}
          </ul>
          {tracks.length > PREVIEW_COUNT && (
            <div className="px-4 pt-1">
              <Button small variant="ghost" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
                {expanded ? 'Свернуть' : `Показать все (${tracks.length})`}
              </Button>
            </div>
          )}
        </>
      )}
    </section>
  );
}
