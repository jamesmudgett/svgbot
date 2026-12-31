import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslate } from "../i18n";
import { fetchHealthInfo, type HealthInfo } from "./client";

export function useService() {
  const t = useTranslate();
  const [health, setHealth] = useState<HealthInfo | null>();
  const latest = useRef(0);
  const refresh = useCallback(async () => {
    const request = ++latest.current;
    const info = await fetchHealthInfo();
    if (request === latest.current) setHealth(info);
  }, []);

  useEffect(() => {
    void refresh();
    window.addEventListener("focus", refresh);
    return () => {
      latest.current++;
      window.removeEventListener("focus", refresh);
    };
  }, [refresh]);

  const limit = health?.web_ui_free_rate_limit_per_hour ?? 3;
  const unconfigured = health?.payments && health.payment_protocols?.length === 0;
  const unavailable = unconfigured ? t("notReady") : health === null ? t("offline") : null;
  let usage = t(unconfigured ? "paused" : "checkLimit");
  if (health && !unconfigured) {
    if (!health.payments) usage = t("noCap");
    else if (!health.free_web_ui || !limit) usage = t("paidOnly");
    else usage = t("cap", limit);
  }
  return { health, limit, usage, unavailable, unconfigured, refresh };
}

export type Service = ReturnType<typeof useService>;
