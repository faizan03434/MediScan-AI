const assert = require('node:assert/strict');
const fs = require('node:fs');

const file = 'src/app/compare/[scanId].tsx';
const source = fs.readFileSync(file, 'utf8');
assert.ok(!source.includes('confidenceScore ?? 0'), 'missing confidence must not be coerced to zero');
assert.ok(!source.includes('Model output difference'), 'compare must not show a model-output difference');
assert.ok(!/\b(curr|prev)Score\b/.test(source), 'compare must not compute a confidence delta');
assert.ok(!/\.toFixed\(\s*1\s*\)/.test(source), 'compare must not format a fabricated decimal trend');
assert.ok(source.includes('Clinical change not assessed'), 'compare must state clinical change is not assessed');
assert.ok(source.includes('This research preview stores photo history only'), 'compare must describe photo-history-only scope');
assert.ok(
  source.includes('This page does not assess disease change or provide a diagnosis'),
  'compare disclaimer must not imply clinical monitoring',
);
assert.match(
  source,
  /previousScan\.confidenceScore\s*!=\s*null\s*&&\s*currentScan\.confidenceScore\s*!=\s*null/,
  'confidence row must require both scans to have an explicit non-null confidence',
);
assert.match(
  source,
  /previousScan\.confidenceScore\s*>\s*0\s*&&\s*currentScan\.confidenceScore\s*>\s*0/,
  'policy abstention sentinel confidence (0) must not be displayed as a percentage',
);
console.log('PASS: compare screen preserves null confidence and does not fabricate a clinical trend');
