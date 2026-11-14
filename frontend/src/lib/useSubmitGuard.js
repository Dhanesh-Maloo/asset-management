import { useCallback, useRef, useState } from 'react';

/**
 * Prevents double submits. Wrap an async handler:
 *   const [save, saving] = useSubmitGuard(async (e) => { ... });
 *   <Button type="submit" disabled={saving}>{saving ? 'Saving...' : 'Save'}</Button>
 * A ref blocks a second call in the same tick (fast double-click), state drives the disabled UI.
 */
export function useSubmitGuard(handler) {
  const running = useRef(false);
  const [busy, setBusy] = useState(false);
  const guarded = useCallback(async (...args) => {
    if (args[0] && typeof args[0].preventDefault === 'function') args[0].preventDefault();
    if (running.current) return undefined;
    running.current = true;
    setBusy(true);
    try {
      return await handler(...args);
    } finally {
      running.current = false;
      setBusy(false);
    }
  }, [handler]);
  return [guarded, busy];
}
