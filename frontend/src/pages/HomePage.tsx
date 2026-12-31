import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  ArrowRight, ArrowUpRight, CheckCircle2, ChevronDown, Coins, Download,
  Gift, Image as ImageIcon, Link2, LoaderCircle, SquareTerminal, Upload, X,
} from "lucide-react";
import {
  createVectorizeJob, estimateVectorizePrice, pollJob, svgDownloadUrl,
  type ComplexityQuote, type EngineChoice, type JobStatus, type QualityTier, type VectorizeSource,
} from "../api/client";
import { ApiError } from "../api/errors";
import type { Service } from "../api/service";
import { ConversionDetails, Preview } from "../components/Preview";
import { useTranslate } from "../i18n";

const examples = ["flower", "peak", "planet", "fox"] as const;
const engines = ["auto", "vtracer_mono", "vtracer_smooth", "vtracer"] as const;

export default function HomePage({ service }: { service: Service }) {
  const t = useTranslate();
  const picker = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const [loadingExample, setLoadingExample] = useState(false);
  const [enteringUrl, setEnteringUrl] = useState(false);
  const [source, setSource] = useState<VectorizeSource | null>(null);
  const [quality, setQuality] = useState<QualityTier>("standard");
  const [engine, setEngine] = useState<EngineChoice>("auto");
  const [busy, setBusy] = useState(false);
  const [job, setJob] = useState<JobStatus | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [quote, setQuote] = useState<ComplexityQuote | null>(null);
  const [remaining, setRemaining] = useState<string | null>(null);
  const result = job?.result;
  const { health, usage, unavailable, unconfigured } = service;
  const inputsDisabled = Boolean(unavailable || loadingExample);

  useEffect(() => {
    setQuote(null);
    if (!source || !health?.payments || unconfigured) return;
    let stale = false;
    void estimateVectorizePrice(source, quality).then(q => {
      if (!stale) setQuote(q);
    });
    return () => { stale = true; };
  }, [source, quality, health?.payments, unconfigured]);

  function select(next: VectorizeSource | null) {
    setSource(next);
    setJob(null);
    setError(null);
    setEnteringUrl(false);
  }

  function chooseFile(file?: File) {
    if (!file) return;
    if (!file.type.startsWith("image/") || file.type === "image/svg+xml") {
      setError(new ApiError("badFile"));
    } else if (file.size > 20 * 1024 * 1024) {
      setError(new ApiError("tooBig"));
    } else {
      select({ kind: "file", file });
    }
  }

  async function example(name: string) {
    setLoadingExample(true);
    try {
      const response = await fetch(`/assets/${name}.png`);
      if (!response.ok) throw new Error();
      const blob = await response.blob();
      chooseFile(new File([blob], `${name}.png`, { type: blob.type }));
    } catch {
      setError(new ApiError("exampleFailed"));
    } finally {
      setLoadingExample(false);
    }
  }

  async function convert() {
    if (!source || busy || unavailable) return;
    setBusy(true);
    setError(null);
    setJob(null);
    try {
      const submission = await createVectorizeJob(source, { quality, engine, fontless: true });
      setRemaining(submission.remaining);
      const finished = await pollJob(submission.jobId, setJob);
      if (finished.status === "failed") setError(new ApiError("failed", finished.error));
    } catch (e) {
      setError(e instanceof ApiError ? e : new ApiError("failed"));
      if (e instanceof ApiError && e.key === "paymentRequired") setRemaining(null);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={`converter${source ? " editing" : ""}`}>
      <div className="hero">
        <h1>
          {t("heading")}{" "}
          <span className="selection">SVG
            <i /><i /><i /><i />
            <svg viewBox="0 0 36 40" aria-hidden="true">
              <path d="M4 3L32 21 19 23 12 35Z" strokeLinejoin="round" strokeWidth="5" />
            </svg>
          </span>
        </h1>
        <p>{t("intro")}</p>
      </div>

      <section className="workspace" aria-label={t("converter")}>
        {!source ? (
          <div className={`dropzone${dragging ? " dragging" : ""}`}
            onDragOver={e => { e.preventDefault(); setDragging(!inputsDisabled); }}
            onDragLeave={e => {
              if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragging(false);
            }}
            onDrop={e => {
              e.preventDefault();
              setDragging(false);
              if (!inputsDisabled) chooseFile(e.dataTransfer.files[0]);
            }}>
            <img className="pictures" src="/assets/pictures.svg" alt="" draggable={false} />
            <h2>{t(dragging ? "release" : enteringUrl ? "paste" : "drop")}</h2>
            {enteringUrl ? (
              <form className="url-form" onSubmit={e => {
                e.preventDefault();
                if (inputsDisabled) return;
                const url = String(new FormData(e.currentTarget).get("url")).trim();
                if (!/^https?:\/\//i.test(url)) return setError(new ApiError("badLink"));
                select({ kind: "url", url });
              }}>
                <p>{t("direct")}</p>
                <input autoFocus required disabled={inputsDisabled} type="url" name="url" placeholder="https://example.com/logo.png" aria-label={t("paste")} />
                <div className="actions">
                  <button type="button" onClick={() => select(null)}>{t("cancel")}</button>
                  <button className="primary" disabled={inputsDisabled}>{t("add")} <ArrowRight /></button>
                </div>
              </form>
            ) : (
              <>
                <p>{t("formats")} <span className="dot">·</span> {t("size")}</p>
                <input hidden type="file" ref={picker} disabled={inputsDisabled} accept="image/*"
                  onChange={e => { chooseFile(e.target.files?.[0]); e.target.value = ""; }} />
                <div className="actions">
                  <button className="primary" disabled={inputsDisabled} onClick={() => picker.current?.click()}><Upload />{t("upload")}</button>
                  <button disabled={inputsDisabled} onClick={() => { setEnteringUrl(true); setError(null); }}><Link2 />{t("fromUrl")}</button>
                </div>
              </>
            )}
          </div>
        ) : (
          <>
            <div className="file-row">
              {result ? <CheckCircle2 /> : <ImageIcon />}
              <strong>{result ? t("result") : source.kind === "url" ? source.url : source.file.name}</strong>
              <button disabled={busy} onClick={() => select(null)} aria-label={t(result ? "newImage" : "remove")}>
                {result && t("newImage")} <X />
              </button>
            </div>
            <Preview source={source} result={result} />
            {result ? (
              <div className="output">
                <a className="button primary" href={svgDownloadUrl(job.job_id)} download>
                  <Download /> {t("download")} <small>{(new Blob([result.svg]).size / 1024).toFixed(1)} KB</small>
                </a>
                <ConversionDetails metrics={result.metrics} />
              </div>
            ) : (
              <div className="controls">
                <label>{t("quality")}
                  <select value={quality} disabled={busy} onChange={e => setQuality(e.target.value as QualityTier)}>
                    <option value="standard">{t("standard")}</option>
                    <option value="high">{t("high")}</option>
                  </select>
                  <ChevronDown />
                </label>
                <label>{t("engine")}
                  <select value={engine} disabled={busy} onChange={e => setEngine(e.target.value as EngineChoice)}>
                    {engines.map(key => <option key={key} value={key}>{t(key)}</option>)}
                  </select>
                  <ChevronDown />
                </label>
                <button className="primary" disabled={busy || Boolean(unavailable)} onClick={convert}>
                  {busy ? <><LoaderCircle className="spin" />{t("busy")}</> : <>{t("convert")}<ArrowRight /></>}
                </button>
              </div>
            )}
            {busy && <p role="status" className="progress">{t(job?.phase ?? "queued")}…</p>}
          </>
        )}

        {(unavailable || error) && (
          <p className="notice" role="alert">
            {unavailable ?? (error && `${t(error.key)} ${error.message}`)}{" "}
            {(unconfigured || error?.key === "paymentRequired" || error?.key === "notReady") &&
              <Link to="/docs#payments">{t("payments")} <ArrowRight size={14} /></Link>}
            {unavailable && <button onClick={() => { setError(null); void service.refresh(); }}>{t("refresh")}</button>}
          </p>
        )}
        <div className="workspace-foot">
          {!source && !enteringUrl && (
            <div className="examples">
              <span>{t("examples")}</span>
              {examples.map(name => (
                <button key={name} title={t(name)} disabled={inputsDisabled} onClick={() => example(name)}>
                  <img src={`/assets/${name}.png`} alt={t(name)} />
                </button>
              ))}
            </div>
          )}
          {quote && <span>{t("quote")}: ${quote.price_usd} USD · {t(quote.tier)}</span>}
          <Link className="usage" to="/docs#pricing">
            <Gift size={17} /> <span>{usage}
              {remaining !== null && health?.payments && health.free_web_ui &&
                <small>{t("remaining", remaining)}</small>}
            </span>
          </Link>
        </div>
      </section>
      <nav className="guides" aria-label={t("docs")}>
        <Link to="/docs#agent-api"><SquareTerminal />{t("agent")} <ArrowUpRight /></Link>
        <Link to="/docs#payments"><Coins />{t("payments")} <ArrowUpRight /></Link>
      </nav>
    </div>
  );
}
