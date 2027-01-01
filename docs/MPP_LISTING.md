# SvgBot MPP directory submission

After deploying the API, validate `https://api.svg.bot/openapi.json` with `npx mppx discover validate https://api.svg.bot/openapi.json`. Confirm the `POST /api/vectorize` offer matches the live Tempo challenge. Register the OpenAPI URL on [MPPScan](https://www.mppscan.com/register).

The [curated MPP directory](https://mpp.dev/services#list-your-service) is a separate submission. Add this entry to `services` in [Tempo's registry](https://github.com/tempoxyz/mpp/blob/main/schemas/services.ts). It describes SvgBot's first-party integration on Tempo mainnet with USDC.e. The free estimator, polling and download routes do not require payment.

```ts
{
  id: "svgbot",
  name: "SvgBot",
  owners: [{ id: 318119, login: "jamesmudgett" }],
  url: "https://svg.bot",
  serviceUrl: "https://api.svg.bot",
  description:
    "Convert raster logos, icons and illustrations into scalable SVGs. Auto mode tries multiple VTracer settings and compares each rendered SVG with the source. For logos, it balances color and edge accuracy while penalizing jagged or excessive paths. For illustrations and photos, it prioritizes color fidelity.",
  categories: ["media"],
  integration: "first-party",
  tags: ["svg", "vectorization", "image-processing", "logos"],
  docs: {
    homepage: "https://svg.bot/docs",
    apiReference: "https://api.svg.bot/openapi.json",
  },
  provider: { name: "SvgBot", url: "https://svg.bot" },
  realm: "api.svg.bot",
  intent: "charge",
  payments: [TEMPO_PAYMENT],
  endpoints: [
    {
      route: "POST /api/vectorize",
      desc: "Start a conversion with a multipart file or image_url. Returns a job_id for polling and SVG download.",
      dynamic: true,
      amountHint: "$0.01 to $0.03 per conversion based on image complexity and quality",
      unitType: "conversion",
      docs: "https://svg.bot/docs",
    },
    { route: "POST /api/estimate", desc: "Preview the conversion price without paying." },
    { route: "GET /api/jobs/{job_id}", desc: "Get job status, the selected trace and candidate scores." },
    { route: "GET /api/jobs/{job_id}/svg", desc: "Download the completed SVG." },
  ],
},
```

In the directory checkout, run `pnpm generate:discovery`, `pnpm check:types` and `pnpm build`, then use the [service pull request template](https://github.com/tempoxyz/mpp/blob/main/.github/PULL_REQUEST_TEMPLATE/service.md). Publication requires maintainer review.
