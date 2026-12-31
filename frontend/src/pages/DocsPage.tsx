import { useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { ArrowUpRight, Check, Coins, Copy, Layers, SquareTerminal, Tags } from "lucide-react";
import { apiUrl } from "../api/errors";
import type { Service } from "../api/service";
import { useTranslate } from "../i18n";
import "./docs.css";

const sections = [
  ["how-it-works", "how", Layers],
  ["pricing", "pricing", Tags],
  ["agent-api", "agent", SquareTerminal],
  ["payments", "payments", Coins],
] as const;

const endpoints = [
  ["GET", "/.well-known/agent-api", "discovery"],
  ["GET", "/.well-known/mpp-discovery", "methods"],
  ["GET", "/health", "health"],
  ["POST", "/api/estimate", "estimate"],
  ["POST", "/api/vectorize", "start"],
  ["GET", "/api/jobs/{job_id}", "poll"],
  ["GET", "/api/jobs/{job_id}/svg", "getSvg"],
] as const;

const defaults = [
  { tier: "simple", price_usd: "0.01" },
  { tier: "standard", price_usd: "0.015" },
  { tier: "complex", price_usd: "0.02" },
  { tier: "ultra", price_usd: "0.03" },
] as const;

function Example() {
  const t = useTranslate();
  const [state, setState] = useState<"copy" | "copied" | "copyFailed">("copy");
  const base = new URL(apiUrl("/api"), window.location.origin).href;
  const code = `curl -F 'file=@logo.png' -F 'quality=standard' \\
  '${base}/estimate'

curl -i -F 'file=@logo.png' -F 'quality=standard' \\
  -F 'engine=auto' -F 'fontless=true' \\
  '${base}/vectorize'`;

  async function copy() {
    try {
      await navigator.clipboard.writeText(code);
      setState("copied");
    } catch {
      setState("copyFailed");
    }
    setTimeout(() => setState("copy"), 2500);
  }

  return (
    <div className="snippet">
      <div>
        {t("example")}
        <button onClick={copy} aria-live="polite">
          {state === "copied" ? <Check /> : <Copy />} {t(state)}
        </button>
      </div>
      <pre><code>{code}</code></pre>
    </div>
  );
}

export default function DocsPage({ service }: { service: Service }) {
  const t = useTranslate();
  const { hash } = useLocation();
  const { health, limit, usage, unavailable } = service;
  const tiers = health?.x402?.pricing_tiers;
  return (
    <main className="documentation">
      <nav aria-label={t("guide")}>
        <strong>{t("guide")}</strong>
        {sections.map(([id, key, Icon]) => (
          <Link key={id} to={`#${id}`} aria-current={(hash || "#how-it-works") === `#${id}` ? "location" : undefined}>
            <Icon size={17} /> {t(key)}
          </Link>
        ))}
      </nav>
      <article>
        <h1>{t("docs")}</h1>
        <section id="how-it-works">
          <h2>{t("how")}</h2>
          <p>{t("pipeline")}</p>
          <ol>
            <li><h3>{t("prepare")}</h3><p>{t("prepareBody")}</p><p>{t("dimensions")}</p></li>
            <li><h3>{t("trace")}</h3><p>{t("traceBody")}</p></li>
            <li><h3>{t("refine")}</h3><p>{t("refineBody")}</p></li>
          </ol>
        </section>
        <section id="pricing">
          <h2>{t("pricing")}</h2>
          <h3>{t("freeTier")}</h3>
          <p>{t("limitInfo", limit)}</p>
          {(health || unavailable) && (
            <p className={unavailable ? "notice" : "access"}>
              <strong>{t("current")}:</strong> {unavailable ?? usage}
            </p>
          )}
          <h3>{t(health?.payments === false ? "inactive" : tiers?.length ? "configured" : "defaults")}</h3>
          <p>{t("tierInfo")}</p>
          <table>
            <thead><tr><th>{t("tier")}</th><th>{t("price")} (USD)</th></tr></thead>
            <tbody>
              {(tiers?.length ? tiers : defaults).map(({ tier, price_usd }) => (
                <tr key={tier}><td>{t(tier)}</td><td>${price_usd}</td></tr>
              ))}
            </tbody>
          </table>
          <p>{t("freeOps")} <Link to="#payments">{t("payments")}</Link></p>
        </section>
        <section id="agent-api">
          <h2>{t("agent")}</h2>
          <p>{t("apiIntro")}</p>
          <dl className="endpoints">
            {endpoints.map(([method, path, key]) => (
              <div key={key}>
                <dt>
                  <code className={method === "POST" ? "post" : undefined}>{method}</code>
                  {method === "GET" && !path.includes("{") ? (
                    <a href={apiUrl(path)} target="_blank" rel="noreferrer">
                      {path} <ArrowUpRight size={15} />
                    </a>
                  ) : path}
                </dt>
                <dd>{t(key)}</dd>
              </div>
            ))}
          </dl>
          <p>{t("fields")} <code>vtracer</code>, <code>vtracer_smooth</code>, <code>vtracer_mono</code>.</p>
          <Example />
        </section>
        <section id="payments">
          <h2>{t("payments")}</h2>
          <p>{t("paymentIntro")}</p>
          <h3><a href="https://docs.x402.org/" target="_blank" rel="noreferrer">x402 · USDC <ArrowUpRight size={16} /></a></h3>
          <p>{t("x402")}</p>
          <h3><a href="https://mpp.dev/guides/one-time-payments" target="_blank" rel="noreferrer">MPP · Tempo <ArrowUpRight size={16} /></a></h3>
          <p>{t("mpp")}</p>
          <p>{t("after")}</p>
        </section>
      </article>
    </main>
  );
}
