import { useEffect, useState } from "react";
import { useTranslate } from "../i18n";
import { fetchHealthInfo, type HealthInfo } from "./client";

export function useService() {
  const t = useTranslate();
  const [health, setHealth] = useState<HealthInfo | null>();

  useEffect(() => {
    let cancelled = false;
    async function refresh() {
      const info = await fetchHealthInfo();
      if (!cancelled) setHealth(info);
    }
    void refresh();
    window.addEventListener("focus", refresh);
    return () => {
      cancelled = true;
      window.removeEventListener("focus", refresh);
    };
  }, []);

  const limit = health?.web_ui_free_rate_limit_per_hour ?? 3;
  const unconfigured = health?.payments && health.payment_protocols?.length === 0;
  const unavailable = unconfigured ? t("notReady") : health === null ? t("offline") : null;
  let usage = t("checkLimit");
  if (health && !unconfigured) {
    if (!health.payments) usage = t("noCap");
    else if (!health.free_web_ui || !limit) usage = t("paidOnly");
    else usage = t("cap", limit);
  }
  return { health, limit, usage, unavailable, unconfigured };
}

export type Service = ReturnType<typeof useService>;
