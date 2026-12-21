import { useEffect, useRef, useState } from "react";
import { useLibraryActions } from "../api/library";
import type { Asset } from "../api/types";
import { useT } from "../i18n";
import { ErrorNote } from "./ErrorNote";

type Stroke = { x: number; y: number }[];

export function InpaintDialog({ asset, onClose }: { asset: Asset; onClose: () => void }) {
  const t = useT();
  const { inpaint } = useLibraryActions();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const imgRef = useRef<HTMLImageElement | null>(null);
  const [size, setSize] = useState<{ w: number; h: number }>({ w: 512, h: 512 });
  const [brush, setBrush] = useState(28);
  const [strokes, setStrokes] = useState<{ pts: Stroke; r: number }[]>([]);
  const [drawing, setDrawing] = useState(false);
  const [instruction, setInstruction] = useState("");
  const [prompt, setPrompt] = useState("");
  const [count, setCount] = useState(1);
  const [tier, setTier] = useState<"draft" | "preview" | "final">("final");

  useEffect(() => {
    const el = dialogRef.current;
    if (el && !el.open && typeof el.showModal === "function") el.showModal();
  }, []);

  useEffect(() => {
    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => {
      imgRef.current = img;
      setSize({ w: img.naturalWidth || 512, h: img.naturalHeight || 512 });
    };
    img.src = `/api/assets/${asset.id}/file`;
  }, [asset.id]);

  useEffect(() => {
    const c = canvasRef.current;
    if (!c) return;
    const ctx = c.getContext("2d");
    if (!ctx) return;
    ctx.clearRect(0, 0, c.width, c.height);
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.strokeStyle = "rgba(235, 64, 52, 0.55)";
    for (const s of strokes) {
      if (s.pts.length === 0) continue;
      ctx.lineWidth = s.r;
      ctx.beginPath();
      ctx.moveTo(s.pts[0]!.x, s.pts[0]!.y);
      for (let i = 1; i < s.pts.length; i++) ctx.lineTo(s.pts[i]!.x, s.pts[i]!.y);
      if (s.pts.length === 1) ctx.lineTo(s.pts[0]!.x + 0.1, s.pts[0]!.y + 0.1);
      ctx.stroke();
    }
  }, [strokes, size]);

  const point = (e: React.PointerEvent<HTMLCanvasElement>) => {
    const c = canvasRef.current!;
    const rect = c.getBoundingClientRect();
    return {
      x: ((e.clientX - rect.left) / rect.width) * c.width,
      y: ((e.clientY - rect.top) / rect.height) * c.height,
    };
  };

  const exportMaskDataUrl = () => {
    const out = document.createElement("canvas");
    out.width = size.w;
    out.height = size.h;
    const ctx = out.getContext("2d")!;
    ctx.fillStyle = "#000000";
    ctx.fillRect(0, 0, out.width, out.height);
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.strokeStyle = "#ffffff";
    for (const s of strokes) {
      if (s.pts.length === 0) continue;
      ctx.lineWidth = s.r;
      ctx.beginPath();
      ctx.moveTo(s.pts[0]!.x, s.pts[0]!.y);
      for (let i = 1; i < s.pts.length; i++) ctx.lineTo(s.pts[i]!.x, s.pts[i]!.y);
      if (s.pts.length === 1) ctx.lineTo(s.pts[0]!.x + 0.1, s.pts[0]!.y + 0.1);
      ctx.stroke();
    }
    return out.toDataURL("image/png");
  };

  return (
    <dialog ref={dialogRef} className="preview inpaint-dialog" onClose={onClose}>
      <div className="stack">
        <div className="row">
          <strong>{t("web.inpaint.title")}</strong>
          <span className="spacer" />
          <button type="button" onClick={onClose}>{t("web.close")}</button>
        </div>
        <p className="muted small">{t("web.inpaint.hint")}</p>
        <div
          className="inpaint-stage"
          style={{ display: "flex", justifyContent: "center", alignItems: "center", maxWidth: "100%", overflow: "hidden", borderRadius: 8, background: "#000" }}
        >
          <div style={{ position: "relative", display: "inline-block", lineHeight: 0, maxWidth: "100%" }}>
            <img
              src={`/api/assets/${asset.id}/file`}
              alt=""
              style={{ display: "block", maxWidth: "100%", maxHeight: "52vh", width: "auto", height: "auto", userSelect: "none" }}
            />
            <canvas
              ref={canvasRef}
              width={size.w}
              height={size.h}
              style={{ position: "absolute", inset: 0, width: "100%", height: "100%", cursor: "crosshair", touchAction: "none" }}
              onPointerDown={(e) => {
                e.currentTarget.setPointerCapture(e.pointerId);
                setDrawing(true);
                const pt = point(e);
                setStrokes((prev) => [...prev, { pts: [pt], r: Math.max(8, (brush / 512) * Math.max(size.w, size.h)) }]);
              }}
              onPointerMove={(e) => {
                if (!drawing) return;
                const pt = point(e);
                setStrokes((prev) => {
                  if (prev.length === 0) return prev;
                  const last = prev[prev.length - 1]!;
                  return [...prev.slice(0, -1), { ...last, pts: [...last.pts, pt] }];
                });
              }}
              onPointerUp={() => setDrawing(false)}
            />
          </div>
        </div>
        <div className="row small">
          <label className="row small">
            <span>{t("web.inpaint.brush")}</span>
            <input type="range" min={8} max={80} value={brush} onChange={(e) => setBrush(Number(e.target.value))} />
          </label>
          <button type="button" disabled={strokes.length === 0} onClick={() => setStrokes((s) => s.slice(0, -1))}>
            {t("web.inpaint.undo")}
          </button>
          <button type="button" disabled={strokes.length === 0} onClick={() => setStrokes([])}>
            {t("web.inpaint.clear")}
          </button>
        </div>
        <label className="field">
          <span>{t("web.inpaint.instruction")}</span>
          <textarea rows={2} value={instruction} onChange={(e) => setInstruction(e.target.value)} placeholder={t("web.inpaint.instruction_ph")} />
        </label>
        <details>
          <summary className="small muted">{t("web.inpaint.custom_prompt")}</summary>
          <textarea rows={2} value={prompt} onChange={(e) => setPrompt(e.target.value)} style={{ width: "100%", marginTop: 6 }} />
        </details>
        <div className="row">
          <label className="field">
            <span>{t("web.review.candidates")}</span>
            <select value={count} onChange={(e) => setCount(Number(e.target.value))}>
              {[1, 2, 3, 4].map((n) => <option key={n} value={n}>{n}</option>)}
            </select>
          </label>
          <label className="field">
            <span>{t("web.review.tier")}</span>
            <select value={tier} onChange={(e) => setTier(e.target.value as "draft" | "preview" | "final")}>
              {(["draft", "preview", "final"] as const).map((x) => (
                <option key={x} value={x}>{t(`media.tier.${x}`)}</option>
              ))}
            </select>
          </label>
          <span className="spacer" />
          <button
            type="button"
            className="primary"
            disabled={strokes.length === 0 || !instruction.trim() || inpaint.isPending}
            onClick={() => inpaint.mutate({
              assetId: asset.id,
              mask_data_url: exportMaskDataUrl(),
              instruction: instruction.trim(),
              prompt: prompt.trim(),
              n_candidates: count,
              tier,
            })}
          >
            {t("web.inpaint.submit")}
          </button>
        </div>
        {inpaint.data ? (
          <p className="notice notice-ok small">{t("web.inpaint.done", { n: inpaint.data.queued })}</p>
        ) : null}
        <ErrorNote error={inpaint.error} />
      </div>
    </dialog>
  );
}
