// Headless Expo web transport test. No device, dataset, files or stored credentials required.
const assert = require('node:assert/strict');
const { Buffer } = require('node:buffer');
const fs = require('node:fs');
const zlib = require('node:zlib');
const ts = require('typescript');
const Module = require('node:module');
const live = process.argv.includes('--loopback');
const hosts = live ? JSON.parse(fs.readFileSync(0, 'utf8')) : {};
process.env.EXPO_PUBLIC_API_URL = 'http://127.0.0.1:5000/api/v1';
if (live) {
  for (const url of [hosts.gateway, hosts.upstream]) assert.match(url, /^http:\/\/127\.0\.0\.1:\d+$/);
  process.env.EXPO_PUBLIC_API_URL = hosts.gateway + '/api/v1';
}
global.__DEV__ = true;
global.sessionStorage = { getItem: () => hosts.token };
process.env.EXPO_PUBLIC_RESEARCH_TESTS = 'true';
const load = Module._load;
Module._load = function(name, ...args) {
  if (name === 'react-native') return { Platform: { OS: 'web' } };
  if (['expo-constants', 'expo-secure-store'].includes(name)) return {};
  return load.call(this, name, ...args);
};
require.extensions['.ts'] = (module, file) => module._compile(ts.transpileModule(fs.readFileSync(file, 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, esModuleInterop: true },
}).outputText, file);
const { canTestModel, describeResult, researchError, testModel } = require('../src/services/researchScan');
const api = require('../src/services/api').default;
for (const role of ['User', 'Doctor', 'Admin', undefined]) {
  assert.equal(canTestModel('SkinDisease', role), role === 'Admin');
  assert.equal(canTestModel('Retina', role), false);
}
global.__DEV__ = false;
assert.equal(canTestModel('Anemia', 'Admin'), false);
global.__DEV__ = true;
process.env.EXPO_PUBLIC_RESEARCH_TESTS = 'false';
assert.equal(canTestModel('Wound', 'Admin'), false);
process.env.EXPO_PUBLIC_RESEARCH_TESTS = 'true';
const classes = ['Eczema', 'Melanoma', 'Basal Cell Carcinoma (BCC)', 'Melanocytic Nevus', 'Benign Keratosis-like Lesion (BKL)'];
const sample = {
  clinical_approved: false, research_only: true, status: 'research_only_human_review_required',
  top_class: classes[0], predicted_class: classes[0], top_probability: 0.6, class_order: classes,
  probabilities: Object.fromEntries(classes.map((name, i) => [name, i ? 0.1 : 0.6])),
};
assert.equal(describeResult('SkinDisease', sample).length, 8);
for (const patch of [{ clinical_approved: true }, { research_only: false }, { class_order: [...classes].reverse() },
  { top_class: 'unknown' }, { top_probability: 0.7 }, { probabilities: {} }]) {
  assert.equal(describeResult('SkinDisease', { ...sample, ...patch }), null);
}
for (const [status, code, match] of [[401, '', /Sign in/], [403, '', /denied/], [400, '', /rejected/],
  [503, 'timeout', /timed out/], [503, 'invalid-response', /Invalid model/],
  [503, 'model-unavailable', /checkpoint/], [503, '', /Service unavailable/]]) {
  const message = researchError({ response: { status, data: { errors: [code], message: 'private' } } });
  assert.match(message, match);
  assert.doesNotMatch(message, /private/);
}

// Procedural shapes with a textured background. This exercises the loaders only.
function fixture() {
  const word = n => { const b = Buffer.alloc(4); b.writeUInt32BE(n); return b; };
  const chunk = (name, data) => {
    const bytes = Buffer.concat([Buffer.from(name), data]);
    return Buffer.concat([word(data.length), bytes, word(zlib.crc32(bytes))]);
  };
  const n = 384, rows = Buffer.alloc(n * (1 + 3 * n));
  for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) {
    const oval = (cy, w, h) => ((x - 192) / w) ** 2 + ((y - cy) / h) ** 2 < 1;
    let color = [184, 125, 92];
    if (oval(189, 162, 107)) color = [137, 73, 53];
    if (oval(189, 152, 97)) color = [205, 101, 105];
    if (oval(144, 146, 72)) color = [225, 214, 202];
    if (oval(126, 64, 64)) color = [65, 41, 27];
    if (oval(126, 32, 32)) color = [20, 13, 8];
    if (oval(113, 7, 7)) color = [248, 248, 248];
    const texture = (x * 43 + y * 97 + x * y) % 19 - 9;
    color.forEach((v, i) => { rows[y * (1 + 3 * n) + 1 + x * 3 + i] = Math.min(255, v + texture); });
  }
  return Buffer.concat([Buffer.from('89504e470d0a1a0a', 'hex'),
    chunk('IHDR', Buffer.concat([word(n), word(n), Buffer.from([8, 2, 0, 0, 0])])),
    chunk('IDAT', zlib.deflateSync(rows)), chunk('IEND', Buffer.alloc(0))]);
}

async function run() {
  if (!live) {
    api.defaults.adapter = async config => {
      assert.equal(config.url, '/research/skin/five-class');
      assert.equal(config.headers.get('X-Research-Input'), 'authorized-research');
      assert.deepEqual([...config.data.keys()], ['image']);
      return { data: { success: true, data: sample } };
    };
    const lines = await testModel('SkinDisease', 'data:image/png;base64,AA==', 'authorized-research', new AbortController().signal);
    assert.deepEqual(lines, describeResult('SkinDisease', sample));
    console.log('PASS: Admin gating, research-only multipart routing, model output validation and safe errors');
    return;
  }
  const png = fixture();
  const uri = 'data:image/png;base64,' + png.toString('base64');
  for (const [type, endpoint] of [['SkinDisease', 'skin/five-class'], ['Wound', 'wound/segment'],
    ['Anemia', 'anemia/conjunctiva-roi?summary=true']]) {
    const data = new FormData();
    data.append('image', new Blob([png], { type: 'image/png' }), 'fixture.png');
    const direct = await fetch(hosts.upstream + '/api/v1/research/' + endpoint, {
      method: 'POST', redirect: 'error', body: data,
      headers: { Authorization: 'Bearer ' + hosts.key, 'X-Research-Input': 'synthetic' },
    });
    const call = () => testModel(type, uri, 'synthetic', new AbortController().signal);
    if (type === 'Anemia' && direct.status === 422) {
      await assert.rejects(call, /region rejected/);
      console.log('Anemia \u00b7 synthetic ROI rejected consistently');
      continue;
    }
    assert.equal(direct.status, 200);
    const expected = describeResult(type, await direct.json());
    assert.ok(expected);
    const lines = await call();
    assert.deepEqual(lines, expected);
    console.log(lines.join(' | '));
  }
}
run().catch(error => {
  if (!live) throw error;
  // Never print Axios errors, connection information, tokens or request bodies.
  console.error('Loopback assertion failed', error.name, error.code || '', error.stack?.split('\n').find(x => x.includes('at run '))?.match(/:\d+:\d+/)?.[0]);
  process.exitCode = 1;
});
