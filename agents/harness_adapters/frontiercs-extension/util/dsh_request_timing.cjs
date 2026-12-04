// Measure client-observed model HTTP request time without reading headers or bodies.
const { channel } = require('node:diagnostics_channel');
const { appendFileSync } = require('node:fs');
const { performance } = require('node:perf_hooks');

const active = new WeakMap();
const output = process.env.FCS_LLM_TIMING_PATH;
const origin = process.env.FCS_LLM_TIMING_ORIGIN;
let sequence = 0;

function write(row) {
  // Measurement errors must not change model or grading behavior.
  try {
    appendFileSync(output, JSON.stringify(row) + '\n', { mode: 0o644 });
  } catch {}
}

channel('undici:request:create').subscribe(({ request }) => {
  if (!output || request.method !== 'POST' || String(request.origin) !== origin ||
      !/\/messages\/?$/.test(request.path.split('?')[0])) return;
  const id = process.pid + ':' + ++sequence;
  active.set(request, { id, start: performance.now() });
  write({ id, event: 'start', unix_ms: Date.now() });
});

function finish(request, status, error) {
  const record = active.get(request);
  if (!record) return;
  active.delete(request);
  const row = { id: record.id, event: status, elapsed_ms: performance.now() - record.start };
  const code = error?.cause?.code || error?.code;
  if (typeof code === 'string' && /^[A-Z0-9_]{1,50}$/.test(code)) row.error_code = code;
  write(row);
}
channel('undici:request:trailers').subscribe(({ request }) => finish(request, 'finish'));
channel('undici:request:error').subscribe(({ request, error }) => finish(request, 'error', error));
