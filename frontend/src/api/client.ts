export type QualityTier = "standard" | "high";
export type EngineChoice =
  | "auto"
  | "vtracer"
  | "vtracer_smooth"
  | "vtracer_mono";

/** Keep in sync with `backend/app/models/schemas.py::JobPhase`. */
export type JobPhase =
  | "queued"
  | "fetching"
  | "preprocessing"
  | "vtracer"
  | "vtracer_smooth"
  | "vtracer_mono"
  | "refining"
  | "smoothing"
  | "sanitizing"
  | "done"
  | "failed";

/** Which post-process smoothing method (if any) produced the final SVG. */
export type SmoothingMethod = "none" | "supersample" | "bezier_refit";

export interface CandidateScore {
  engine: string;
  dino: number;
  lpips: number;
  mean: number;
  selected: boolean;
  tried: number;
}

export interface JobMetrics {
  dino_score: number | null;
  lpips: number | null;
  engine: string;
  candidates_tried: number;
  path_count: number;
  ms: number;
  base_dino_score?: number | null;
  refine_passes?: number;
  refine_coverage?: number;
  candidate_scores?: CandidateScore[];
  decision?: string;
  smoothing_applied?: boolean;
  smoothing_method?: SmoothingMethod;
  smoothing_delta?: number;
}

export interface JobResult {
  svg: string;
  width: number;
  height: number;
  metrics: JobMetrics;
}

export interface JobStatus {
  job_id: string;
  status: "queued" | "running" | "completed" | "failed";
  phase?: JobPhase;
  progress: string;
  result?: JobResult;
  error?: string;
}

export interface HealthInfo {
  status: string;
  payments: boolean;
  free_web_ui?: boolean;
  web_ui_free_rate_limit_per_hour?: number;
  payment_protocols?: string[];
  dynamic_pricing?: boolean;
  price_per_conversion_usd?: string;
  x402?: {
    pricing_tiers?: { tier: ComplexityQuote["tier"]; price_usd: string }[];
  };
}

export interface ComplexityQuote {
  tier: "simple" | "standard" | "complex" | "ultra";
  score: number;
  multiplier: number;
  base_price_usd: string;
  price_usd: string;
  x402_price: string;
  kind: string;
  width: number;
  height: number;
  palette_size: number;
  edge_density: number;
  file_bytes: number;
  quality: string;
  dynamic_pricing: boolean;
}

export type VectorizeSource = { kind: "file"; file: File } | { kind: "url"; url: string };

import { ApiError, httpError, apiUrl } from "./errors";
export { API_BASE } from "./errors";

export async function fetchHealthInfo(): Promise<HealthInfo | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 5000);
  try {
    const res = await fetch(apiUrl("/health"), { signal: controller.signal });
    if (!res.ok) return null;
    return (await res.json()) as HealthInfo;
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

export async function estimateVectorizePrice(
  source: VectorizeSource,
  quality: QualityTier
): Promise<ComplexityQuote | null> {
  const form = new FormData();
  if (source.kind === "file") {
    form.append("file", source.file);
  } else {
    form.append("image_url", source.url);
  }
  form.append("quality", quality);

  try {
    const res = await fetch(apiUrl("/api/estimate"), {
      method: "POST",
      body: form,
    });
    if (!res.ok) return null;
    return (await res.json()) as ComplexityQuote;
  } catch {
    return null;
  }
}

export async function createVectorizeJob(
  source: VectorizeSource,
  options: {
    quality: QualityTier;
    engine: EngineChoice;
    fontless: boolean;
  }
): Promise<{ jobId: string; remaining: string | null }> {
  const form = new FormData();
  if (source.kind === "file") {
    form.append("file", source.file);
  } else {
    form.append("image_url", source.url);
  }
  form.append("quality", options.quality);
  form.append("engine", options.engine);
  form.append("fontless", String(options.fontless));

  let res: Response;
  try {
    res = await fetch(apiUrl("/api/vectorize"), {
      method: "POST",
      headers: { "X-SvgBot-Client": "web-ui" },
      body: form,
    });
  } catch {
    throw new ApiError("connection");
  }

  if (!res.ok) {
    const text = await res.text();
    if (res.status === 402) {
      const price = res.headers.get("X-SvgBot-Price-USD");
      throw new ApiError("paymentRequired", price ? `$${price} USD` : "");
    }
    throw httpError(res, text);
  }
  const data = await res.json();
  return {
    jobId: data.job_id,
    remaining: res.headers.get("X-SvgBot-WebUI-Free-Remaining"),
  };
}

export async function getJob(jobId: string): Promise<JobStatus> {
  let res: Response;
  try {
    res = await fetch(apiUrl(`/api/jobs/${jobId}`));
  } catch {
    throw new ApiError("connection");
  }
  if (!res.ok) {
    const text = await res.text();
    throw httpError(res, text);
  }
  return res.json();
}

export async function pollJob(
  jobId: string,
  onUpdate?: (job: JobStatus) => void,
  intervalMs = 800
): Promise<JobStatus> {
  for (;;) {
    const job = await getJob(jobId);
    onUpdate?.(job);
    if (job.status === "completed" || job.status === "failed") {
      return job;
    }
    await new Promise((r) => setTimeout(r, intervalMs));
  }
}

export function svgDownloadUrl(jobId: string): string {
  return apiUrl(`/api/jobs/${jobId}/svg`);
}
