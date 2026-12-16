import { Box } from '@mui/material';
import { useEffect, useRef, type FC, type KeyboardEvent, type PointerEvent } from 'react';

interface CasePaneSplitterProps {
  label: string;
  controls: string;
  width: number;
  min: number;
  max: number;
  side: 'left' | 'right';
  active?: boolean;
  onResize: (width: number) => void;
}

const CasePaneSplitter: FC<CasePaneSplitterProps> = ({
  label,
  controls,
  width,
  min,
  max,
  side,
  active = true,
  onResize
}) => {
  const cleanup = useRef<() => void>(() => {});
  useEffect(() => () => cleanup.current(), []);
  useEffect(() => {
    if (!active) {
      cleanup.current();
    }
  }, [active]);

  const resize = (value: number) => onResize(Math.max(min, Math.min(max, value)));

  const onPointerDown = (event: PointerEvent) => {
    if (event.button !== 0) {
      return;
    }

    event.preventDefault();
    cleanup.current();

    const start = event.clientX;
    const pointerId = event.pointerId;

    const move = (next: globalThis.PointerEvent) => {
      if (next.pointerId !== pointerId) {
        return;
      }

      if ((next.buttons & 1) === 0) {
        cleanup.current();
        return;
      }

      resize(width + (next.clientX - start) * (side === 'left' ? 1 : -1));
    };

    const stop = (next: globalThis.PointerEvent) => {
      if (next.pointerId === pointerId) {
        cleanup.current();
      }
    };

    cleanup.current = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', stop);
      window.removeEventListener('pointercancel', stop);
    };

    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', stop);
    window.addEventListener('pointercancel', stop);
  };

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      event.preventDefault();
      resize(width + (event.key === 'ArrowRight' ? 10 : -10) * (side === 'left' ? 1 : -1));
    } else if (event.key === 'Home' || event.key === 'End') {
      event.preventDefault();
      resize(event.key === 'Home' ? min : max);
    }
  };

  return (
    <Box
      role="separator"
      tabIndex={0}
      aria-label={label}
      aria-controls={controls}
      aria-orientation="vertical"
      aria-valuemin={min}
      aria-valuemax={max}
      aria-valuenow={width}
      onPointerDown={onPointerDown}
      onKeyDown={onKeyDown}
      sx={{
        width: 3,
        flexShrink: 0,
        cursor: 'col-resize',
        touchAction: 'none',
        bgcolor: 'divider',
        '&:hover, &:focus-visible': { bgcolor: 'primary.main' }
      }}
    />
  );
};

export default CasePaneSplitter;
