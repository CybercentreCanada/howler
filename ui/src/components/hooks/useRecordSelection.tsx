import { ParameterContext } from 'components/app/providers/ParameterProvider';
import { RecordContext } from 'components/app/providers/RecordProvider';
import type React from 'react';
import { useCallback, useState } from 'react';
import { useContextSelector } from 'use-context-selector';

export interface RecordSelectionItem {
  howler: { id: string };
}

const useRecordSelection = (items: RecordSelectionItem[]) => {
  const selectedHits = useContextSelector(RecordContext, ctx => ctx.selectedRecords);
  const addHitToSelection = useContextSelector(RecordContext, ctx => ctx.addRecordToSelection);
  const removeHitFromSelection = useContextSelector(RecordContext, ctx => ctx.removeRecordFromSelection);
  const clearSelectedHits = useContextSelector(RecordContext, ctx => ctx.clearSelectedRecords);

  const setSelected = useContextSelector(ParameterContext, ctx => ctx.setSelected);

  const [lastSelected, setLastSelected] = useState<string | null>(null);

  const onClick = useCallback(
    (e: React.MouseEvent<HTMLElement>, hit: RecordSelectionItem) => {
      setLastSelected(hit.howler.id);

      if (e.ctrlKey) {
        document.getSelection()?.removeAllRanges();

        if (selectedHits.some(_hit => _hit.howler.id === hit.howler.id)) {
          removeHitFromSelection(hit.howler.id);
        } else {
          addHitToSelection(hit.howler.id);
        }

        e.stopPropagation();
        return;
      }

      if (e.shiftKey) {
        document.getSelection()?.removeAllRanges();

        if (selectedHits.length < 1) {
          addHitToSelection(hit.howler.id);
        } else if (lastSelected) {
          const lastSelectedIndex = items.findIndex(_hit => _hit.howler.id === lastSelected);
          const currentIndex = items.findIndex(_hit => _hit.howler.id === hit.howler.id);

          if (lastSelectedIndex < 0 || currentIndex < 0) {
            addHitToSelection(hit.howler.id);
            e.stopPropagation();
            return;
          }

          const lowerBound = lastSelectedIndex < currentIndex ? lastSelectedIndex : currentIndex;
          const upperBound = lastSelectedIndex > currentIndex ? lastSelectedIndex : currentIndex;

          for (let i = lowerBound; i <= upperBound; i++) {
            addHitToSelection(items[i]!.howler.id);
          }
        } else {
          addHitToSelection(hit.howler.id);
        }

        e.stopPropagation();
        return;
      }

      clearSelectedHits(hit.howler.id);
      setSelected(hit.howler.id);
    },
    [addHitToSelection, clearSelectedHits, lastSelected, removeHitFromSelection, items, selectedHits, setSelected]
  );

  return { lastSelected, setLastSelected, onClick };
};

export default useRecordSelection;
