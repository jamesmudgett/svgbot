import type { Message } from "../i18n";

export const API_BASE = import.meta.env.VITE_API_BASE ?? "";

export function apiUrl(path: string): string {
  return `${API_BASE.replace(/\/$/, "")}${path}`;
}

export class ApiError extends Error {
  constructor(readonly key: Message, detail = "") {
    super(detail);
  }
}

export function httpError(response: Response, body: string): ApiError {
  let detail = "";
  try {
    const data = JSON.parse(body);
    if (typeof data.detail === "string") detail = data.detail;
  } catch {
    // A platform gateway may return an HTML error instead of FastAPI JSON.
  }
  if (response.status === 503 && detail.includes("no payment processor")) {
    return new ApiError("notReady");
  }
  if (response.status === 503 && response.headers.has("Retry-After")) {
    return new ApiError("retry");
  }
  if (response.status >= 500) return new ApiError("offline");
  if (response.status === 404) return new ApiError("lostJob");
  if (response.status === 413) return new ApiError("smaller");
  return new ApiError("failed", detail);
}
