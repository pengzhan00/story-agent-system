import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, del, post, put } from "./client";
import type { Asset, LibraryItem } from "./types";

const LIVE_MS = 4000;

/** Everything ever made or uploaded, newest first (workshop results and every project). */
export const useAllAssets = () =>
  useQuery({
    queryKey: ["assets", "all"],
    queryFn: () => api<Asset[]>("/api/assets?newest_first=true&limit=1000"),
    refetchInterval: LIVE_MS,
  });

/** Soft-deleted assets (the recycle bin), so they can be restored or permanently removed. */
export const useTrashedAssets = () =>
  useQuery({
    queryKey: ["assets", "trashed"],
    queryFn: () => api<Asset[]>("/api/assets?newest_first=true&include_trashed=true&limit=1000"),
    refetchInterval: LIVE_MS,
  });

export const useLibraryItems = () =>
  useQuery({ queryKey: ["library"], queryFn: () => api<LibraryItem[]>("/api/library"), refetchInterval: LIVE_MS });

export const useLibraryRoles = () => useQuery({ queryKey: ["library", "roles"], queryFn: () => api<string[]>("/api/library/roles") });

export function useLibraryActions() {
  const qc = useQueryClient();
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ["library"] });
    void qc.invalidateQueries({ queryKey: ["assets"] });
  };
  return {
    publish: useMutation({
      mutationFn: (b: { asset_id: string; role: string; name: string; description?: string; meta?: Record<string, unknown>; replace?: boolean }) =>
        post<LibraryItem>("/api/library", b),
      onSuccess: refresh,
    }),
    remove: useMutation({ mutationFn: (id: string) => del(`/api/library/${id}`), onSuccess: refresh }),
    trash: useMutation({ mutationFn: (id: string) => post<Asset>(`/api/assets/${id}/trash`), onSuccess: refresh }),
    // Mark one asset restricted (moves it into the vault) or take it back to the open rating. The server needs an
    // unlocked session to accept a restricted rating; a locked caller gets 403 ``content_locked``.
    rate: useMutation({
      mutationFn: (b: { id: string; rating: string }) => put<Asset>(`/api/assets/${b.id}/rating`, { rating: b.rating }),
      onSuccess: refresh,
    }),
    restore: useMutation({ mutationFn: (id: string) => post<Asset>(`/api/assets/${id}/restore`), onSuccess: refresh }),
    purge: useMutation({ mutationFn: (id: string) => post<Asset>(`/api/assets/${id}/purge`), onSuccess: refresh }),
    // Batch: one call per id (the single-asset endpoints exercise the same guards). Each id is processed and the
    // list refreshes once when done; results are collected so the caller can report how many actually went through.
    trashMany: useMutation({
      mutationFn: async (ids: string[]) => {
        const res = await Promise.allSettled(ids.map((id) => post<Asset>(`/api/assets/${id}/trash`)));
        return res.filter((r) => r.status === "fulfilled").length;
      },
      onSuccess: refresh,
    }),
    purgeMany: useMutation({
      mutationFn: async (ids: string[]) => {
        const res = await Promise.allSettled(ids.map((id) => post<Asset>(`/api/assets/${id}/purge`)));
        return res.filter((r) => r.status === "fulfilled").length;
      },
      onSuccess: refresh,
    }),
    purgeProject: useMutation({
      mutationFn: (p: { projectId: number; includeCurrent: boolean }) =>
        post<{ purged: number; skipped: number }>(
          `/api/assets/purge-project?project_id=${p.projectId}&include_current=${p.includeCurrent}`,
        ),
      onSuccess: refresh,
    }),
    purgeTrash: useMutation({
      mutationFn: () => post<{ purged: number; skipped: number }>("/api/assets/purge-trash"),
      onSuccess: refresh,
    }),
    batchRedo: useMutation({
      mutationFn: (body: { asset_ids: string[]; instruction: string; n_candidates?: number; tier?: string }) =>
        post<{
          queued: number;
          updated: number;
          skipped: number;
          job_ids: string[];
          results?: { asset_id: string; status: "queued" | "skipped" | "error"; error?: string; detail?: string; job_ids?: string[] }[];
        }>("/api/assets/batch-redo", body),
      onSuccess: refresh,
    }),
    inpaint: useMutation({
      mutationFn: (p: { assetId: string; mask_data_url: string; instruction: string; prompt?: string; n_candidates?: number; tier?: string }) =>
        post<{ queued: number; job_ids: string[]; prompt: string }>(`/api/assets/${p.assetId}/inpaint`, {
          mask_data_url: p.mask_data_url,
          instruction: p.instruction,
          prompt: p.prompt ?? "",
          n_candidates: p.n_candidates ?? 1,
          tier: p.tier ?? "final",
        }),
      onSuccess: refresh,
    }),
  };
}
