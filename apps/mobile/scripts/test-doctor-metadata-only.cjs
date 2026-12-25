const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

function walk(directory) {
  return fs.readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const file = path.join(directory, entry.name);
    return entry.isDirectory() ? walk(file) : [file];
  });
}

const doctorDir = path.join('src', 'app', 'doctor');
const screens = walk(doctorDir).filter((file) => file.endsWith('.tsx'));
assert.ok(screens.length >= 5, 'doctor screens inventory unexpectedly small');

for (const file of screens) {
  const source = fs.readFileSync(file, 'utf8');
  assert.ok(!source.includes('ProtectedImage'), `${file} must not use owner-only ProtectedImage`);
  assert.ok(!/\bimageUrl\b/i.test(source), `${file} must not reference owner-only image URLs`);
  assert.ok(!source.includes('/api/v1/media'), `${file} must not fetch owner media endpoints`);
}

const service = fs.readFileSync(path.join('src', 'services', 'doctorService.ts'), 'utf8');
assert.ok(!/imageUrl\s*\??\s*:/.test(service), 'doctor service must not declare an imageUrl field');
assert.ok(service.includes("Omit<ScanResult, 'imageUrl'>"), 'doctor DTO type must omit imageUrl');
assert.ok(service.includes('Promise<DoctorScanHistory>'));
assert.ok(service.includes('Promise<DoctorScanResult>'));

const requestAccess = fs.readFileSync(path.join(doctorDir, 'request-access.tsx'), 'utf8');
assert.ok(requestAccess.includes('if (!allTypes && selectedTypes.length === 0)'));
assert.ok(requestAccess.includes('scanTypes: allTypes ? undefined : selectedTypes'));
assert.ok(requestAccess.includes('disabled={!allTypes && selectedTypes.length === 0}'));

console.log('PASS: doctor screens are metadata-only, no owner-media fetches, and empty explicit scan-type selections are blocked');
