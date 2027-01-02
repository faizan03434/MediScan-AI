const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

function read(rel) {
  return fs.readFileSync(path.join(process.cwd(), rel), 'utf8');
}

const profile = read('src/app/(tabs)/profile.tsx');
const doctorIndex = read('src/app/doctor/index.tsx');
const requestAccess = read('src/app/doctor/request-access.tsx');
const consents = read('src/app/doctor/consents.tsx');
const patientDetail = read('src/app/doctor/patient/[id].tsx');
const patientScan = read('src/app/doctor/patient/scan/[scanId].tsx');
const roleAccess = read('src/utils/roleAccess.ts');

// Execute the same pure role predicates used by the screens, including negative cases.
const ts = require('typescript');
const vm = require('node:vm');
const roles = {};
const js = ts.transpileModule(roleAccess, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText;
vm.runInNewContext(js, { exports: roles });
for (const role of ['Doctor', 'Admin', 'User', 'doctor', 'Doctor ', '', 'Other', undefined, null]) {
  assert.equal(roles.canAccessDoctorPortal(role), role === 'Doctor');
  assert.equal(roles.isAdminRole(role), role === 'Admin');
}

// Profile: Doctor Portal only for doctor portal access; Admin gets web-admin message.
assert.ok(profile.includes('canAccessDoctorPortal(user?.role)'), 'profile must gate Doctor Portal by canAccessDoctorPortal');
assert.ok(!profile.includes("user?.role === 'Doctor' || user?.role === 'Admin' ? [{ label: 'Doctor Portal'"), 'profile must not show Doctor Portal to Admin');
assert.ok(profile.includes('Administration is handled through the web-admin dashboard.'), 'profile must show admin web-admin message');
assert.ok(profile.includes("router.push('/doctor/consents')"), 'profile must keep patient consent requests entry');

// Doctor portal screen: Doctor only, Admin gets web-admin message.
assert.ok(doctorIndex.includes('canAccessDoctorPortal(user?.role)'), 'doctor index must use canAccessDoctorPortal');
assert.ok(doctorIndex.includes("isAdmin ? 'Admin Account' : 'Doctor Access Only'"), 'doctor index must distinguish Admin from Doctor-only');
assert.ok(doctorIndex.includes('Administration is handled through the web-admin dashboard.'), 'doctor index must show admin web-admin message');
assert.ok(doctorIndex.includes('enabled: isDoctor'), 'doctor index queries must be gated to doctor role');

// Genuine doctor-only routes must be role guarded.
for (const [name, source] of Object.entries({ requestAccess, patientDetail, patientScan })) {
  assert.ok(source.includes('canAccessDoctorPortal(user?.role)'), `${name} must check doctor portal role`);
  assert.ok(source.includes('Administration is handled through the web-admin dashboard.'), `${name} must show admin web-admin message`);
  assert.ok(source.includes('Doctor Access Only') || source.includes("'Doctor Access Only'"), `${name} must show doctor-only message`);
}
assert.ok(requestAccess.includes("!patientEmail.trim() || !patientEmail.includes('@')"), 'request-access validation must remain');
assert.ok(patientDetail.includes('enabled: isDoctor,'), 'patient detail patients query must be gated');
assert.ok(patientDetail.includes('enabled: isDoctor && !!patientId,'), 'patient detail scans query must be gated');
assert.ok(patientScan.includes('enabled: isDoctor && !!patientId && !!scanId'), 'patient scan query must be gated');

// Patient-side consent screen must remain available (no doctor-only gate).
assert.ok(consents.includes("doctorService.getReceivedConsents"), 'consents screen must load received consents');
assert.ok(consents.includes("respondToConsent"), 'consents screen must allow respond action');
assert.ok(consents.includes("revokeConsent"), 'consents screen must allow revoke action');
assert.ok(!consents.includes('canAccessDoctorPortal'), 'consents screen must not be doctor-only');
assert.ok(!consents.includes('Doctor Access Only'), 'consents screen must not block patients as doctor-only');

console.log('PASS: doctor portal is doctor-only, admin gets web-admin message, and patient consent screens remain available');
