import api, { BASE_URL } from './api';
import { sessionVersion } from './sessionEvents';
import { appendImage } from '../utils/upload';
import { isAdminRole } from '../utils/roleAccess';
import type { ApiResponse, ScanType } from '../types';

export type Declaration = 'synthetic' | 'authorized-research';
const endpoints = {
  SkinDisease: '/research/skin/five-class',
  Anemia: '/research/anemia/conjunctiva-roi',
  Wound: '/research/wound/segment',
};
export type ResearchType = keyof typeof endpoints;

export function canTestModel(type: ScanType, role?: string): type is ResearchType {
  return __DEV__ && process.env.EXPO_PUBLIC_RESEARCH_TESTS === 'true' &&
    isAdminRole(role) && Object.prototype.hasOwnProperty.call(endpoints, type);
}

const classes = ['Eczema', 'Melanoma', 'Basal Cell Carcinoma (BCC)', 'Melanocytic Nevus',
  'Benign Keratosis-like Lesion (BKL)'];
const malformed = 'Invalid model response. Check the gateway and model versions.';
const record = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === 'object' && !Array.isArray(value);
const unit = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1;
const integers = (value: unknown, count: number): value is number[] =>
  Array.isArray(value) && value.length === count && value.every(Number.isSafeInteger);
const percent = (x: number) => (100 * x).toFixed(3) + '%';

// Only render locally defined copy, bounded numbers and known labels.
export function describeResult(type: ResearchType, result: unknown): string[] | null {
  if (!record(result) || result.research_only !== true || result.clinical_approved !== false) return null;
  if (type === 'SkinDisease') {
    const { class_order: order, probabilities: scores, top_class: top, top_probability: score } = result;
    if (!Array.isArray(order) || order.length !== 5 || classes.some((name, i) => name !== order[i]) ||
        !record(scores) || Object.keys(scores).length !== 5 || !unit(score) ||
        typeof top !== 'string' || !classes.includes(top) || result.predicted_class !== top ||
        result.status !== 'research_only_human_review_required' || scores[top] !== score) return null;
    const values = classes.map(name => scores[name]);
    if (!values.every(unit) || Math.abs(values.reduce((a, b) => a + b, 0) - 1) > 0.001 ||
        score !== Math.max(...values)) return null;
    return ['MobileNetV3-Large · five-class skin', 'Top model label · ' + top,
      'Uncalibrated scores. They do not measure the chance of a diagnosis.',
      ...classes.map((name, i) => name + ' · ' + percent(values[i]))];
  }
  if (type === 'Anemia') {
    const { input_size: size, bbox: box, foreground_fraction: fraction } = result;
    if (result.checkpoint_sha256 !== '8f2eca0af12acccb6836b795b90eeb10230f064fde98f1e1aa800e46b9e320c4' ||
        !integers(size, 2) || !integers(box, 4) || !unit(fraction) || fraction < 0.001 || fraction > 0.6 ||
        size.some(x => x < 64 || x > 8000) || size[0] * size[1] > 20000000 ||
        box.some(x => x < 0) || box[2] > size[0] || box[3] > size[1] ||
        box[2] - box[0] < 16 || box[3] - box[1] < 16) return null;
    return ['Conjunctiva U-Net · MobileNetV3-Small · 384 px',
      'Mask coverage · ' + percent(fraction) + ' of ' + size.join(' × ') + ' px',
      'Padded region (left, top, right, bottom) · ' + box.join(', ') + ' px',
      'Segmentation only. No haemoglobin estimate or anaemia classification.'];
  }
  const { area_px: area, mask_status: status, width, height } = result;
  if (type !== 'Wound' || result.checkpoint_sha256 !== '96a7227786b854b335e2b46c5c0ccb5b2ac4b53342218cb7aa0e7d2408b6b67a' ||
      result.stage !== null || result.stage_status !== 'unavailable' || result.area_cm2 !== null ||
      result.status !== 'uncalibrated' || typeof width !== 'number' || typeof height !== 'number' ||
      typeof area !== 'number' || !integers([area, width, height], 3) || Math.min(width, height) < 32 ||
      Math.max(width, height) > 4096 || width * height > 8000000 || area < 0 || area > width * height ||
      (status !== 'empty' && status !== 'interior' && status !== 'border_contact') ||
      (area === 0) !== (status === 'empty')) return null;
  return ['Wound U-Net · 96 px baseline', 'Predicted mask · ' + area + ' pixels in ' + width + ' × ' + height,
    'Mask status · ' + status, 'Uncalibrated. Stage and physical area are unavailable.'];
}

export function researchError(error: unknown): string {
  const response = record(error) && record(error.response) ? error.response : {};
  const reason = record(response.data) && Array.isArray(response.data.errors) ? response.data.errors[0] : null;
  if (reason === 'invalid-response') return malformed;
  if (reason === 'model-unavailable') return 'Model unavailable. Check the checkpoint path, hash and AI key, then restart FastAPI.';
  if (reason === 'timeout' || response.status === 504 ||
      (record(error) && ['ECONNABORTED', 'ETIMEDOUT'].includes(String(error.code))))
    return 'Model request timed out. Check the AI service before retrying.';
  if (response.status === 401) return 'Sign in again as an Admin.';
  if (response.status === 403 || reason === 'input-disabled')
    return 'Access denied. Check Admin access, Development mode and input permissions.';
  if ([400, 413, 415, 422].includes(Number(response.status)))
    return 'Image or region rejected. Choose a clear JPEG, PNG or WebP under 10 MB with the correct anatomy.';
  if (response.status === 429) return 'Too many requests. Wait before retrying.';
  return 'Service unavailable. Check the connection, gateway and internal AI key.';
}

export async function testModel(type: ResearchType, uri: string, declaration: Declaration, signal: AbortSignal) {
  if (declaration === 'authorized-research' &&
      !/^(https:\/\/|http:\/\/(localhost|127\.0\.0\.1|\[::1\])(:\d+)?\/)/i.test(BASE_URL)) {
    throw new Error('Use a trusted HTTPS gateway or USB loopback for authorized research images.');
  }
  const revision = sessionVersion();
  const form = new FormData();
  let lines: string[] | null;
  try {
    await appendImage(form, uri);
    if (signal.aborted || revision !== sessionVersion()) throw new Error();
    const { data } = await api.post<ApiResponse<unknown>>(endpoints[type], form, {
      headers: { 'Content-Type': 'multipart/form-data', 'X-Research-Input': declaration },
      timeout: 60000, signal,
    });
    lines = data?.success === true ? describeResult(type, data.data) : null;
  } catch (error) {
    throw new Error(researchError(error));
  }
  if (!lines || signal.aborted || revision !== sessionVersion()) throw new Error(malformed);
  return lines;
}
