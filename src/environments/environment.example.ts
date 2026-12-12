/**
 * Environment template — SAFE TO COMMIT (no real key).
 *
 * Setup:
 *   1. Copy this file to `environment.ts` (and `environment.prod.ts` for prod builds).
 *
 * `environment.ts` / `environment.prod.ts` are gitignored.
 *
 * No API key is required: map tiles come from keyless OpenStreetMap / CartoDB
 * sources via Leaflet.
 */
export const environment = {
  production: false,
  useSimulator: true,
};
