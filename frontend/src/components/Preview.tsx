import { useEffect, useRef, useState } from "react";
import { Maximize2, X } from "lucide-react";
import type { JobMetrics, JobResult, VectorizeSource } from "../api/client";
import { useTranslate } from "../i18n";
import BeforeAfterCompare from "./BeforeAfterCompare";
import SvgPreview from "./SvgPreview";

export function Preview({ source, result }: { source: VectorizeSource; result?: JobResult }) {
  const t = useTranslate();
  const [url, setUrl] = useState("");
  const [broken, setBroken] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    setBroken(false);
    const src = source.kind === "url" ? source.url : URL.createObjectURL(source.file);
    setUrl(src);
    return () => {
      if (source.kind === "file") URL.revokeObjectURL(src);
    };
  }, [source]);

  if (!url) return null;
  if (broken && !result) return <div className="preview">{t(source.kind === "file" ? "badFile" : "noPreview")}</div>;

  const media = !result ? (
    <img className="preview-media" src={url} alt={t("original")} onError={() => setBroken(true)} />
  ) : broken ? (
    <SvgPreview svg={result.svg} />
  ) : (
    <BeforeAfterCompare beforeSrc={url} afterSvg={result.svg} aspectRatio={result.width / result.height} />
  );

  return (
    <div className="preview">
      {media}
      <button className="icon-button" aria-label={t("expand")} onClick={() => {
        setExpanded(true);
        dialog.current?.showModal();
      }}><Maximize2 size={18} /></button>
      <dialog ref={dialog} aria-label={t(result ? "compare" : "original")} onClose={() => setExpanded(false)}>
        {expanded && media}
        <button className="icon-button" aria-label={t("close")} onClick={() => dialog.current?.close()}>
          <X size={20} />
        </button>
      </dialog>
    </div>
  );
}

export function ConversionDetails({ metrics: m }: { metrics: JobMetrics }) {
  const t = useTranslate();
  return (
    <details className="metrics">
      <summary>{t("details")}</summary>
      <dl>
        <div><dt>{t("engine")}</dt><dd>{m.engine}</dd></div>
        <div><dt>{t("paths")}</dt><dd>{m.path_count}</dd></div>
        <div><dt>{t("time")}</dt><dd>{m.ms} ms</dd></div>
        <div><dt>DinoScore</dt><dd>{m.dino_score?.toFixed(3)}</dd></div>
        <div><dt>LPIPS</dt><dd>{m.lpips?.toFixed(3)}</dd></div>
        {m.base_dino_score != null && <div><dt>{t("base")}</dt><dd>{m.base_dino_score.toFixed(3)}</dd></div>}
        {m.refine_passes != null && <div><dt>{t("passes")}</dt><dd>{m.refine_passes}</dd></div>}
        {m.refine_coverage != null && <div><dt>{t("coverage")}</dt><dd>{(m.refine_coverage * 100).toFixed(1)}%</dd></div>}
        {m.smoothing_method && <div><dt>{t("smoothing")}</dt><dd>{m.smoothing_method} {m.smoothing_applied && m.smoothing_delta != null && `(Δ ${m.smoothing_delta.toFixed(3)})`}</dd></div>}
      </dl>
      {m.decision && <p>{m.decision}</p>}
      {!!m.candidate_scores?.length && (
        <div className="scroll-table">
          <table>
            <thead><tr><th>{t("engine")}</th><th>DinoScore</th><th>LPIPS</th><th>{t("mean")}</th><th>{t("tried")}</th></tr></thead>
            <tbody>{m.candidate_scores.map(c => (
              <tr key={c.engine} className={c.selected ? "winner" : undefined}>
                <td>{c.engine}{c.selected && " ✓"}</td>
                <td data-label="DinoScore">{c.dino.toFixed(3)}</td>
                <td data-label="LPIPS">{c.lpips.toFixed(3)}</td>
                <td data-label={t("mean")}>{c.mean.toFixed(3)}</td>
                <td data-label={t("tried")}>{c.tried}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      )}
    </details>
  );
}
