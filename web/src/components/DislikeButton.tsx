import { useState } from 'react';
import { setDisliked, useDisliked } from '../lib/dislikes';
import { next, stopListening, useListen } from '../lib/listen';
import { IconButton, cx } from './ui';

/** «Не нравится» for the current track in the player, next to ♥. Disliking the playing track skips it. */
export function DislikeButton({
  songId,
  refId,
  artist,
  title,
  size = 20,
  className,
}: {
  songId?: string | null;
  refId?: string | null;
  artist?: string | null;
  title: string;
  size?: number;
  className?: string;
}) {
  const [busy, setBusy] = useState(false);
  const target = { ref: refId, nd_song_id: songId, artist, title };
  const disliked = useDisliked(target);
  const playing = useListen((s) => !!refId && s.track?.ref === refId);
  if (!songId && !refId) return null;
  return (
    <IconButton
      icon="ban"
      size={size}
      aria-pressed={disliked}
      label={disliked ? `Убрать «Не нравится» с «${title}»` : `«${title}» — не нравится`}
      disabled={busy}
      onClick={async () => {
        setBusy(true);
        try {
          const ok = await setDisliked(target, !disliked);
          if (ok && !disliked && playing && !next()) stopListening();
        } finally {
          setBusy(false);
        }
      }}
      className={cx(disliked ? '!text-accent' : 'text-muted hover:text-fg', className)}
    />
  );
}
