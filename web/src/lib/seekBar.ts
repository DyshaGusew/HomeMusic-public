import { useCallback, useState, type CSSProperties, type FormEvent } from 'react';
import { seek, useListen } from './listen';

export function useSeekBar(trackRef: string | undefined) {
  const position = useListen((s) => s.position);
  const duration = useListen((s) => s.duration);
  const phase = useListen((s) => s.phase);
  const [scrub, setScrub] = useState<{ trackRef: string | undefined; position: number } | null>(null);

  const ref = useCallback((input: HTMLInputElement | null) => {
    if (!input) return;
    // The native change event fires when the slider commits, including taps that update after pointerup.
    const commit = () => {
      seek(input.valueAsNumber);
      setScrub(null);
    };
    input.addEventListener('change', commit);
    return () => input.removeEventListener('change', commit);
  }, []);

  const shownPos = scrub && scrub.trackRef === trackRef ? scrub.position : Math.min(position, duration || position);
  const pct = duration ? Math.min(100, (shownPos / duration) * 100) : 0;
  return {
    duration,
    phase,
    shownPos,
    inputProps: {
      ref,
      'aria-label': 'Перемотка',
      type: 'range',
      min: 0,
      max: Math.max(1, Math.round(duration)),
      step: 1,
      value: Math.round(shownPos),
      disabled: !duration || phase === 'resolving' || phase === 'error',
      style: { '--p': `${pct}%` } as CSSProperties,
      onInput: (e: FormEvent<HTMLInputElement>) => setScrub({ trackRef, position: e.currentTarget.valueAsNumber }),
      onPointerCancel: () => setScrub(null),
      onBlur: () => setScrub(null),
    },
  };
}
