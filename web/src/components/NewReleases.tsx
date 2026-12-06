import { useState, type ReactNode } from 'react';
import type { AlbumOut, CatalogArtist } from '../api/types';
import { ArtistBubble, ReleaseCard } from './catalog';
import { Button, SectionTitle } from './ui';

export function NewReleaseRow({ albums, title = 'Новинки', showArtist = false }: {
  albums: AlbumOut[];
  title?: string;
  showArtist?: boolean;
}) {
  return <PreviewRow title={title} items={albums} card={(album) => <ReleaseCard album={album} showArtist={showArtist} />} />;
}

export function FavoriteArtistRow({ artists }: { artists: CatalogArtist[] }) {
  return <PreviewRow title="Любимые исполнители" items={artists} card={(artist) => <ArtistBubble artist={artist} />} />;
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
