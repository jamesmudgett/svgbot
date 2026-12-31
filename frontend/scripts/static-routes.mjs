import { copyFileSync, mkdirSync } from "node:fs";

// Static hosts without an SPA catchall need a document for direct visits.
for (const route of ["docs", "terms", "privacy"]) {
  mkdirSync(`dist/${route}`, { recursive: true });
  copyFileSync("dist/index.html", `dist/${route}/index.html`);
}
