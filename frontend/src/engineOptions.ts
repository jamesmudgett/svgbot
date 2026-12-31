import type { EngineChoice } from "./api/client";

export type EngineOption = {
  value: EngineChoice;
  /** Short label for the <select> option */
  selectLabel: string;
  /** Best-for tag shown in docs */
  bestFor: string;
  /** Longer copy for the info section */
  description: string;
};

export const DEFAULT_ENGINE: EngineChoice = "auto";

export const ENGINE_OPTIONS: EngineOption[] = [
  {
    value: "auto",
    selectLabel: "Auto (default, runs all CV passes, picks best score)",
    bestFor: "Best overall accuracy on logos, icons, and photos",
    description:
      "Runs every applicable tracing strategy, scores candidates with multi-scale CIELAB color fidelity, Scharr/SSIM edge alignment, and a vector parsimony penalty, then refines and smooths the winner.",
  },
  {
    value: "vtracer_mono",
    selectLabel: "VTracer monochrome (best for 1-2 color logos)",
    bestFor: "High-contrast 1-2 color logos",
    description:
      "Discovers exact interior brand colors in CIE Lab space, upsamples for sub-pixel boundaries, and traces clean simplified splines with zero anti-aliasing color drift.",
  },
  {
    value: "vtracer_smooth",
    selectLabel: "VTracer smooth (best for multi-color logos)",
    bestFor: "Multi-color logos, icons, brand marks",
    description:
      "Discovers the exact flat-color palette from low-gradient interior pixels, removes 3rd-color anti-aliasing fringes, and traces simplified cubic Bezier curves while preserving transparency and sharp corners.",
  },
  {
    value: "vtracer",
    selectLabel: "VTracer (best for photos and gradients)",
    bestFor: "Photos, gradients, many colors",
    description:
      "Traces color regions without palette quantization, preserving photographic detail and smooth gradients. Auto-tune sweeps a parameter grid and keeps the highest-scoring result.",
  },
];

/** Candidates inside Auto mode, in run order. */
export const AUTO_ENGINES: Pick<EngineOption, "selectLabel" | "bestFor" | "description">[] = [
  {
    selectLabel: "VTracer",
    bestFor: "Photos, gradients, many colors",
    description: "Direct color-region tracing with logo- or photo-specific auto-tune grids.",
  },
  {
    selectLabel: "VTracer smooth",
    bestFor: "Multi-color logos, icons, brand marks",
    description:
      "Interior-pixel CIELAB palette discovery, sub-pixel AA de-fringing, and spline simplification (skipped for photos).",
  },
  {
    selectLabel: "VTracer monochrome",
    bestFor: "1-2 color brand marks and wordmarks",
    description:
      "Exact 1-2 color sub-pixel tracing; runs when the image is detected as monochrome to produce minimal clean paths.",
  },
];

export function engineOption(value: EngineChoice): EngineOption {
  return ENGINE_OPTIONS.find((o) => o.value === value) ?? ENGINE_OPTIONS[0];
}
