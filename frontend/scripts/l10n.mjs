import { readFileSync } from "node:fs";
import assert from "node:assert/strict";

const catalog = JSON.parse(readFileSync(new URL("../src/locales/messages.json", import.meta.url)));
const placeholders = text => text.match(/\{\w+\}/g)?.sort() ?? [];

for (const [key, translations] of Object.entries(catalog)) {
  assert.equal(translations.length, 2, `Expected English and Spanish for ${key}`);
  const [en, es] = translations;
  assert.ok(en.trim() && es.trim(), `Empty translation: ${key}`);
  assert.deepEqual(placeholders(es), placeholders(en), `Placeholder mismatch: ${key}`);
}
console.log(`Verified ${Object.keys(catalog).length} messages in English and Spanish.`);
