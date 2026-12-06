import { useState, type ReactNode } from 'react';
import type { AlbumOut, CatalogArtist } from '../api/types';
import { ArtistBubble, ReleaseCard } from './catalog';
import { Button, Cover, SectionTitle } from './ui';
import { enc, Link } from '../lib/router';
import { tracksWord } from '../lib/format';

export function NewReleaseRow({ albums, title = 'Новинки', showArtist = false }: {
  albums: AlbumOut[];
  title?: string;
  showArtist?: boolean;
}) {
  return <PreviewRow title={title} items={albums} card={(album) => <ReleaseCard album={album} showArtist={showArtist} />} />;
}

export function FavoriteArtistRow({ artists, counts }: { artists: CatalogArtist[]; counts: Record<string, number> }) {
  return <PreviewRow title="Любимые исполнители" items={artists} card={(artist) => (
    <div className="w-28">
    {artist.source === 'nd' ? (
      <Link to={artist.ref.startsWith('nd:') ? `/lib/artist/${enc(artist.id)}` : `/search?q=${enc(artist.name)}`}
        className="flex w-28 flex-col items-center gap-2 text-center">
        <Cover size={104} round icon="user" />
        <span className="line-clamp-2 text-sm leading-tight">{artist.name}</span>
      </Link>
    ) : <ArtistBubble artist={artist} />}
      <p className="mt-1 text-center text-xs text-muted">
        {tracksWord(counts[artist.ref] ?? 0)} в понравившихся
      </p>
    </div>
  )} />;
}

function PreviewRow<T extends { ref: string }>({ items, title, card }: {
  items: T[];
  title: string;
  card: (item: T) => ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  if (!items.length) return null;

  return (
    <section aria-label={title}>
      <SectionTitle right={items.length > 5 && (
        <Button small variant="ghost" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          {expanded ? 'Свернуть' : 'Показать все'}
        </Button>
      )}>
        {title}
      </SectionTitle>
      <div className={expanded
        ? 'grid grid-cols-2 gap-3 px-4 sm:grid-cols-4 lg:grid-cols-5'
        : 'flex snap-x gap-3 overflow-x-auto px-4 pb-2'}>
        {(expanded ? items : items.slice(0, 5)).map((item) => (
          <div key={item.ref} className={expanded ? 'min-w-0' : 'w-36 shrink-0 snap-start'}>
            {card(item)}
          </div>
        ))}
      </div>
    </section>
  );
}
