import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { useContentStatus } from "../api/content";

/** Whether a masked (restricted) preview may be opened, and which ones the viewer already opened on purpose.
 *
 * A restricted take stays a blurred tile until it is opened one by one, even while the content lock is unlocked:
 * unlocking is not "show everything now", it only allows the reveal. Every preview that goes through ``AssetPreview``
 * follows this, so the library, the review board, the workshop and the creative panel behave the same. */
export interface RevealState {
  unlocked: boolean;
  maskedName: string | null;
  revealed: Set<string>;
  reveal: (id: string) => void;
  hide: (id: string) => void;
  revealMany: (ids: string[]) => void;
  hideAll: () => void;
}

const FALLBACK: RevealState = {
  unlocked: false,
  maskedName: null,
  revealed: new Set(),
  reveal: () => undefined,
  hide: () => undefined,
  revealMany: () => undefined,
  hideAll: () => undefined,
};

const Ctx = createContext<RevealState | null>(null);

export function ContentRevealProvider({ children }: { children: ReactNode }) {
  const status = useContentStatus();
  const unlocked = Boolean(status.data?.unlocked);
  const maskedName = (status.data?.ratings ?? []).find((r) => r.mask_ui)?.name ?? null;
  const [revealed, setRevealed] = useState<Set<string>>(new Set());
  // Locking or unlocking starts masked again: an unlock is permission to reveal, not a reason to show all at once.
  useEffect(() => {
    setRevealed(new Set());
  }, [unlocked]);
  const reveal = useCallback((id: string) => setRevealed((prev) => new Set([...prev, id])), []);
  const hide = useCallback((id: string) => setRevealed((prev) => {
    const next = new Set(prev);
    next.delete(id);
    return next;
  }), []);
  const revealMany = useCallback((ids: string[]) => setRevealed((prev) => new Set([...prev, ...ids])), []);
  const hideAll = useCallback(() => setRevealed(new Set()), []);
  const value = useMemo(
    () => ({ unlocked, maskedName, revealed, reveal, hide, revealMany, hideAll }),
    [unlocked, maskedName, revealed, reveal, hide, revealMany, hideAll],
  );
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

/** Outside the provider (a component rendered on its own, e.g. in a test) nothing is masked by this layer. */
export function useReveal(): RevealState {
  return useContext(Ctx) ?? FALLBACK;
}
