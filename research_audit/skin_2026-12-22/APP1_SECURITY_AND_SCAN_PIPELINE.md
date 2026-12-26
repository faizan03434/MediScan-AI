# APP-1 — Critical Security Containment and AI Scan Pipeline

- **Repository:** `D:\MediScan\MediScan-AI-research`
- **Original repository (never modified):** `D:\MediScan\MediScan-AI`
- **Branch:** `research/skin-experiments`
- **Audit date:** 2026-12-25
- **Constraint summary:** work only inside `D:\MediScan\MediScan-AI-research`; no commits, pushes, resets, rebases, cleans, or staging. No SCIN data access beyond the aggregate progress JSON. No model training, dataset changes, checkpoint changes, taxonomy changes, calibration tuning, external AI calls, or database migrations.

**Evidence convention:** every factual statement is labelled
- **Verified** — backed by repository file/line references given in the text or tables, or by test output recorded in section 18;
- **INFERENCE** — a code-reading conclusion (no tests were executed during the investigation phase; tests were executed only for the focused and full backend suites recorded in section 18);
- **Assumption** — a design decision required by the task, explicitly called out in the relevant section.

Severity labels used: `CRITICAL`, `HIGH`, `MEDIUM`, `LOW`, `INFO`.

---

## 1. Executive summary

**Verified — what was implemented:**

1. **RecommendationService containment (Part A).** The GPT-4o `RecommendationService` remains fully preserved (class, interface, all three methods, DI registration, prompts, fallbacks), but it is now **disabled by default**. A new gate, `IsRecommendationServiceEnabled()` (`backend\MediScan.Infra\External\RecommendationService.cs:30`), reads the `Recommendation:Enabled` configuration key and treats any missing/false value as disabled. While disabled, all three public methods return the existing controlled fallback and never reach `CallGptAsync`, so no external provider request can be initiated. Unsupported HIPAA-compliance claims were removed from implementation text: the system prompt (lines 43-46), the Swagger description (`backend\MediScan.API\Program.cs:252`), and the `PatientConsent` doc comment (`backend\MediScan.Core\Entities\PatientConsent.cs:12`).
2. **Scan pipeline repair (Part B).** The double policy application was removed. The upstream AI-server response is now parsed and validated once (`AiInferenceService.ParseUpstreamResponse`, `backend\MediScan.Infra\External\AiInferenceService.cs:81`) into an `AiInferenceResult`, and the single release-policy gate `ClinicalScanPolicy.Resolve` (with `IsPolicyCompatible`) is applied exactly once on that result. Policy-compatible upstream results are preserved; anything else fails closed to the release policy. `ScanService.CreateScanAsync` (lines 72-80) no longer re-applies the policy, and `ScanService.MapToDto` (line 201, gate at line 217) no longer blanket-overrides stored values.
3. **Regression tests added:** `backend\MediScan.Tests\RecommendationServiceContainmentTests.cs` (5 tests) and `backend\MediScan.Tests\ScanPipelinePolicyTests.cs` (4 tests). All pre-existing tests still pass unmodified.

**Test results (recorded in section 18):** full backend suite = 123 passed, 5 skipped (Postgres-only), 0 failed.

**Explicitly not done (by design):** the web-admin authentication migration (Part C is design-only), mounting or deleting the legacy FastAPI routers (Part D is investigation-only), and any change to taxonomies, checkpoints, calibration, datasets, or database migrations.

**Verdict:** research-stage only; not production-ready; not clinically validated. The application still fails closed everywhere a validated clinical result is absent.

---

## 2. Product proposal alignment

**Verified — proposal requirements as provided in the task context:**

- A: five-class skin taxonomy (Melanoma, BCC, BKL, NV, Eczema) with EfficientNet-B3, YOLOv8 region detection, transfer learning, baselines and an inconclusive outcome for low-confidence predictions.
- B: binary anemia screening (lower-eyelid pallor), YOLOv8, EfficientNet-B4, pallor-related image features.
- C: five-stage wound-healing classifier (Fresh, Granulating, Infected, Chronic, Healed) with segmentation, coin/reference detection, OpenCV pixel-to-cm calibration, approximate wound area in cm².
- D: React Native mobile app, .NET 9 gateway, FastAPI inference server, JWT auth, role-based access, user consent, audit logging, scan orchestration, DB/persistence, image storage, doctor and admin portals, Azure OpenAI GPT-4o for structured non-diagnostic recommendations.
- E: user image capture and gallery upload, scan results, confidence and uncertainty, urgency guidance, personalized non-diagnostic advice, scan history, consent management, doctor referrals, doctor access/review, admin functionality, audit logging, secure authentication.
- F: future extensions only (eye, tongue, posture); live video, multilingual support and clinical trials outside scope.

**Verified — current implementation (read-only evidence):**

- The current skin models are research configurations: four-class (`skin-4class-v0.4-champion`) and six-class (`skin-6class-v0.3-champion`) with ConvNeXt/DINOv2/Goldilocks ConvNeXt Tiny members, single-model and ensemble modes, TTA, calibration (`selected_tau`, `calibration_temperature`) and abstention (`abstain_threshold`). The model cards/manifests explicitly do not claim `clinical_approved` or `commercial_release_allowed` (see `services/skin_inference.py` manifest checks).
- The .NET scan pipeline does not call the model-backed skin triage (`/api/v1/research/skin/triage`); it calls the research-preview detect endpoints (`/api/v1/detect/{module}`) via `AiInferenceService._endpoints` (`backend\MediScan.Infra\External\AiInferenceService.cs:16-25`).
- No task in this release has independent clinical acceptance: `ClinicalScanPolicy` (`backend\MediScan.Core\Services\ClinicalScanPolicy.cs:7-8`) states that an upstream score, flag or recommendation cannot authorize diagnosis, prescriptions or follow-up. Every scan surfaces the fail-closed policy unless the upstream result is policy-compatible.

**INFERENCE:** the proposal's clinical scope (A-D) is not implemented; the implemented scope is research previews plus research triage. The taxonomy reconciliation is recorded in section 11.

---

## 3. Initial Git state

**Verified — recorded before any modification (read-only `git status`):**

- Branch: `research/skin-experiments`, tracking `origin/main`; ahead of `origin/main` by 1 commit (Phase A commit `1d3fa3750fa51c26c09a5b7a9b036d3573cf0a58`).
- Pre-existing modified file: `Untitled2.ipynb` (18 insertions, 3 deletions) — not touched by this task.
- Pre-existing untracked paths (preserved, not touched):
  - `ai-server/dataset_engineering/`
  - `ai-server/evaluation/`
  - `ai-server/research_contracts.py`
  - `ai-server/schemas/`
  - `ai-server/scripts/export_phasebc_schemas.py`
  - `ai-server/scripts/generate_phasebc_examples.py`
  - `ai-server/tests/test_phaseb_evaluation.py`
  - `ai-server/tests/test_phasec_dataset_engineering.py`
  - `research_audit/` (including the architecture audit `research_audit\skin_2026-12-22\APPLICATION_ARCHITECTURE_AUDIT.md`)
- Nothing was staged, committed, or pushed during this task.

**Post-task state (after implementation):** the same baseline, plus the modified files listed in section 17 and the two new report files (`backend\MediScan.Tests\RecommendationServiceContainmentTests.cs`, `backend\MediScan.Tests\ScanPipelinePolicyTests.cs`, `research_audit\skin_2026-12-22\APP1_SECURITY_AND_SCAN_PIPELINE.md`).

---

## 4. SCIN downloader status observed

**Verified — aggregate progress JSON** (`D:\MediScan-Data\SCIN\1.0.0\audit\acquisition_progress.json`, read once; no raw image paths, filenames, or individual manifests inspected):

- `acquisition_status`: `downloading`
- `acquisition_finalization_status.json`: **not present** (finalization has not run)
- Completed / expected objects: **2048 / 10379**; remaining: **8331**
- Completed / expected bytes: **2,465,884,357 / 12,581,188,234**; remaining: **10,115,303,877**
- `failed_objects`: 0; `failed_reason_counts`: empty; `retry_count`: 0
- Quarantines at start: 4 stale partial files / 1,048,576 bytes; post-run quarantines: 0
- Pre-verified before resume: 346 files / 415,022,302 bytes
- Current speed ≈ 443,303 B/s; ETA ≈ 6.3 h (from `elapsed_seconds`/`estimated_remaining_seconds`)
- `process_id`: 20424 (downloader still active)
- Governance flags: `legal_approved: false`, `privacy_approved: false`, `governance_status: pending_legal_privacy_review`, `training_authorized: false`, `clinical_approved: false`
- Integrity/verification counts: `verification_completed: 346`, `verification_total: 346`

**INFERENCE:** the acquisition is still running and was not interrupted; no downloader was restarted or duplicated.

---

## 5. Full RecommendationService call graph

**Verified — graph (all paths inside `D:\MediScan\MediScan-AI-research`):**

```text
Program.cs (DI)
  └─ backend\MediScan.API\Program.cs:229
       builder.Services.AddHttpClient<IRecommendationService, RecommendationService>(...)
        └─ backend\MediScan.Core\Interfaces\IRecommendationService.cs:24-40
             interface IRecommendationService
               ├─ Task<ScanRecommendation> GetScanAdviceAsync(ScanType, string, float, User?)
               ├─ Task<DrugSafetyAnalysis> AnalyzePrescriptionSafetyAsync(List<string>, string?, string?)
               └─ Task<string> EnrichDrugInfoAsync(string, string)
                  ▼ (implementation)
           backend\MediScan.Infra\External\RecommendationService.cs
             ├─ GetScanAdviceAsync (line 34) — builds system+user prompt; user prompt embeds
             │  patient context (age/gender/medical history) at lines 48-55 when userContext is supplied
             ├─ AnalyzePrescriptionSafetyAsync (line 106) — user prompt embeds patientAge/patientConditions
             ├─ EnrichDrugInfoAsync (line 179)
             └─ CallGptAsync (line 196) — reads Azure:OpenAI:Endpoint/ApiKey/DeploymentName/ApiVersion
                (lines 198-201) and POSTs to the Azure OpenAI chat-completions URL.
                  ▼ callers
           backend\MediScan.Core\Services\MedicationService.cs:13,20,26
             injects IRecommendationService but never calls any of its methods (no `_ai.` usage).
```

**Verified — direct/indirect callers:**

- `GetScanAdviceAsync`, `AnalyzePrescriptionSafetyAsync`, `EnrichDrugInfoAsync`: **no callers anywhere in the repository** (grep across all `.cs` files: only declarations in the interface and implementation).
- `IRecommendationService` (as a type): injected into `MedicationService` (constructor parameter at line 20, stored in `_ai` at line 26) but unused.
- Controllers/endpoints/background jobs: none reference the recommendation service.

**Verified — patient data passed into prompts (if the feature were ever enabled):**

- `GetScanAdviceAsync` builds `userPrompt` from `userContext.AgeYears`, `userContext.Gender`, `userContext.MedicalHistory` (lines 48-55).
- `AnalyzePrescriptionSafetyAsync` builds the prompt from `patientAge` / `patientConditions` (same pattern at lines ~113-120).
- These values are only reachable if `Recommendation:Enabled=true`; while disabled the methods return the fallback before any prompt is built.

**INFERENCE:** the service is effectively unreachable today (no callers), but it is registered in DI, so it must be treated as a landmine: enabling it would send patient context to an external Azure OpenAI endpoint.

---

## 6. External patient-data transmission analysis

**Verified — transmission path (code):**

1. A caller invokes `IRecommendationService.GetScanAdviceAsync(...)` / `AnalyzePrescriptionSafetyAsync(...)` / `EnrichDrugInfoAsync(...)`.
2. Each method builds a prompt. For `GetScanAdviceAsync`, if `userContext` is non-null, the user prompt contains `Patient age: ...`, `Gender: ...`, `Medical history: ...` (lines 48-55).
3. `CallGptAsync` (line 196) reads `Azure:OpenAI:Endpoint`, `Azure:OpenAI:ApiKey`, `Azure:OpenAI:DeploymentName`, `Azure:OpenAI:ApiVersion` (lines 198-201) and, if endpoint+key are configured, POSTs the system+user messages to `{endpoint}/openai/deployments/{deployment}/chat/completions?api-version=...` with the `api-key` header (lines 209-214).
4. The HTTP call goes through the typed `HttpClient` registered at `Program.cs:229`.

**Verified — the transmission is currently impossible:**

- The new gate `IsRecommendationServiceEnabled()` (line 30) returns false unless `Recommendation:Enabled` is set to a boolean true in configuration. All three public methods return their controlled fallback before `CallGptAsync` is reached (gates at lines 40, 111, 181).
- Regression tests prove no provider request occurs while disabled (`RecommendationServiceContainmentTests` — the mock handler throws if called and `CallCount == 0` is asserted).

**Verified — logging of patient data:**

- No log statement includes `systemPrompt`, `userPrompt`, patient age/gender/medical history, scan results, or drug lists. Existing logs only record non-PHI operational messages (e.g., "Azure OpenAI not configured — skipping GPT-4o call", parse-failure warnings, HTTP error status).

**Verified — configuration for the provider:**

- Required keys: `Azure:OpenAI:Endpoint`, `Azure:OpenAI:ApiKey`, `Azure:OpenAI:DeploymentName` (default `gpt-4o`), `Azure:OpenAI:ApiVersion` (default `2024-02-01`).
- If endpoint or key is missing, `CallGptAsync` logs a warning and returns null (lines 206-210), and the caller falls back.

**INFERENCE:** if an operator sets `Recommendation:Enabled=true` without verified legal/privacy/contractual approval, patient context (age, gender, medical history) would be transmitted to the external Azure OpenAI endpoint. This remains an owner decision (section 20).

---

## 7. Security containment implementation (Part A)

**Modified files (details in section 17):**

1. `backend\MediScan.Infra\External\RecommendationService.cs`
   - Added `IsRecommendationServiceEnabled()` (lines 27-31): reads `Recommendation:Enabled`; missing or non-true ⇒ disabled. Comment documents opt-in, fail-closed, disabled-by-default.
   - `GetScanAdviceAsync` gate (line 40): returns `GetFallbackScanAdvice` when disabled.
   - `AnalyzePrescriptionSafetyAsync` gate (line 111): returns the "Unable to analyze prescription at this time…" `DrugSafetyAnalysis`.
   - `EnrichDrugInfoAsync` gate (line 181): returns the "consult your pharmacist or doctor" fallback string.
   - Removed the unsupported HIPAA-compliance claim from the system prompt (lines 43-46).
2. `backend\MediScan.API\Program.cs:252` — Swagger description changed from "HIPAA-aware Medical AI Detection API" to "Medical AI Detection API (research preview; results are not clinical diagnoses)".
3. `backend\MediScan.Core\Entities\PatientConsent.cs:12` — removed the "HIPAA requirement:" comment; replaced with "Explicit consent is required before any data sharing."
4. New tests: `backend\MediScan.Tests\RecommendationServiceContainmentTests.cs`
   - `GetScanAdviceIsDisabledByDefaultAndNeverCallsTheProvider`
   - `AnalyzePrescriptionSafetyIsDisabledByDefaultAndNeverCallsTheProvider`
   - `EnrichDrugInfoIsDisabledByDefaultAndNeverCallsTheProvider`
   - `EnabledWithoutAzureConfigurationStillSkipsProvider`
   - `RecommendationServiceSourceContainsNoHipaaClaims`

**Verified containment properties:**

- While disabled, no HTTP request is issued (mock handler `CallCount == 0`).
- A disabled feature produces a controlled response (existing fallbacks), not an exception or a silent failure.
- Existing recommendation code (class, interface, method bodies, fallbacks) is preserved; no method was deleted or simplified.
- The DI registration (`Program.cs:229`) is unchanged, so `MedicationService`'s injection still resolves; no callers were added.

**Test evidence:** `RecommendationServiceContainmentTests` (5 tests) — passed in the focused run (21 total) and in the full suite.

---

## 8. Existing scan architecture

**Verified — request path (files/functions):**

```text
Mobile/Web client
  → ScanController.CreateScan (backend\MediScan.API\Controllers\ScanController.cs:25-48)
  → ScanService.CreateScanAsync (backend\MediScan.Core\Services\ScanService.cs:40-106)
      ├─ persist ScanRecord (status Processing)
      ├─ storage upload via IStorageService (SanitizedImageStorageService gate:
      │   backend\MediScan.Infra\External\SanitizedImageStorageService.cs:10-59:
      │   content-type allowlist, 10 MB input / 15 MB output bounds, FastAPI /api/v1/images/normalize,
      │   PNG magic verification, only normalized PNG stored)
      ├─ reset stream; call _aiService.RunInferenceAsync (IAiInferenceService)
      │   → AiInferenceService.RunInferenceAsync (backend\MediScan.Infra\External\AiInferenceService.cs:34-76)
      │     → POST to FastAPI detect endpoint (endpoint map lines 16-25: /api/v1/detect/{module})
      │     → ParseUpstreamResponse (lines 81-113): validate result (non-empty string ≤256),
      │       confidence (finite number in [0,1]), details (object), details.module == expected module
      │     → ClinicalScanPolicy.Resolve (single policy gate; upstream result kept only if
      │       policy-compatible, else fail-closed policy)
      ├─ persist result fields on ScanRecord (lines 77-80)
  → API response DTO (ScanResultDto via MapToDto, ScanService.cs:201-226)
  → Frontend renders DetectionResult / ConfidenceScore / DetectionDetails / AiRecommendation
```

**Verified — key types:**

- `AiInferenceResult` (`backend\MediScan.Core\Interfaces\IAiInferenceService.cs:5-12`): `DetectionResult`, `ConfidenceScore`, `DetectionDetails` (JSON), `Recommendation`, `NextScanDays`.
- `ScanResultDto` (`backend\MediScan.Core\DTOs\Scan\CreateScanDto.cs:15-29`): `Id`, `ScanType`, `Status`, `ImageUrl`, `DetectionResult`, `ConfidenceScore` (always null in the DTO mapping), `DetectionDetails`, `AiRecommendation`, `NextScanRecommendation`, `NextScanDate`.
- `ScanRecord` (`backend\MediScan.Core\Entities\ScanRecord.cs:22-44`).
- FastAPI detect endpoints (`ai-server\routers\screening_preview.py:8-38`) return a fixed research-preview response: `result="Inconclusive — clinical model not validated"`, `confidence=0`, `details` with `mode=research_preview`, `clinical_inference=False`, plus a non-diagnostic `recommendation` and `next_scan_days=None`.

---

## 9. Root cause of double-policy behaviour

**Verified — the double application (before the fix):**

1. `AiInferenceService.RunInferenceAsync` validated the upstream HTTP response contract (result/confidence/details) and then **discarded the parsed values**, returning `ClinicalScanPolicy.ForCurrentRelease(scanType)` unconditionally (old line 82: "Upstream self-declared confidence/release flags cannot override acceptance evidence." followed by `return ClinicalScanPolicy.ForCurrentRelease(scanType);`).
2. `ScanService.CreateScanAsync` called `_aiService.RunInferenceAsync(...)` without using its result (old line 73: `await _aiService.RunInferenceAsync(...)`), then **overwrote** the result with `var aiResult = ClinicalScanPolicy.ForCurrentRelease(dto.ScanType);` (old line 75) and stored that policy result (old lines 77-80).
3. `ScanService.MapToDto` **re-applied** the policy for every DTO: `var safe = ClinicalScanPolicy.ForCurrentRelease(scan.ScanType);` (old line 203) and mapped `DetectionResult`/`DetectionDetails`/`AiRecommendation` from `safe` (old lines 209-212).

Result: the policy was applied at least three times on the same path (AI-service layer, ScanService, MapToDto), and validated upstream values were always discarded.

**Verified — the fix (single gate):**

- `AiInferenceService` now converts the validated upstream payload into an `AiInferenceResult` (`ParseUpstreamResponse`, lines 81-113) and passes it through `ClinicalScanPolicy.Resolve` (line 70). `Resolve` keeps the candidate only if `IsPolicyCompatible` (lines 32-45) says it already *is* the release policy result (same detection text, zero confidence, no next-scan guidance) and its details do not claim clinical approval; otherwise it fails closed to `ForCurrentRelease` (lines 16-25).
- `ScanService.CreateScanAsync` (lines 72-80) captures the `AiInferenceResult` from the AI service and applies the same `Resolve` gate exactly once; it no longer overrides with `ForCurrentRelease`.
- `ScanService.MapToDto` (lines 201-226) maps stored values through the same gate (line 217: `var result = ClinicalScanPolicy.Resolve(candidate, scan.ScanType);`), so stored unvalidated values are still sanitized (preserving the behavior pinned by `HistoricalUnvalidatedValuesStayInSourceRecordsButAreNotClinicalDisplayClaims`), while policy-compatible stored values are surfaced.

**Verified — preserved invariants (existing tests still pass):**

- Upstream responses that claim clinical approval (`clinical_inference: true`, `clinical_approved: true`) or carry unapproved payloads are discarded in favor of the policy (pinned by `UpstreamClinicalFlagsDrugsAndScoresCannotOverrideReleasePolicy`).
- Malformed upstream (invalid JSON, missing result/confidence/details, non-finite/out-of-range confidence, wrong `details.module`) throws `HttpRequestException` from `RunInferenceAsync` → scan fails (pinned by `InvalidOrWrongTaskMetadataFailsClosed`).
- Historical scan records with unvalidated values still display the policy (pinned by `HistoricalUnvalidatedValuesStayInSourceRecordsButAreNotClinicalDisplayClaims`).

---

## 10. Before/after scan-flow behaviour (synthetic examples)

**Example 1 — policy-compatible upstream (the current research-preview response).**

Synthetic upstream (what `POST /api/v1/detect/skin` returns today):

```json
{"result":"Inconclusive — clinical model not validated","confidence":0,
 "details":{"module":"skin","mode":"research_preview","clinical_inference":false},
 "recommendation":"Photo saved for your history. This preview cannot determine disease.",
 "next_scan_days":null}
```

- **Before:** the .NET replaced this with the policy result; the API response's `DetectionDetails` was the policy JSON (`status: not_clinically_validated`, `research_preview: true`) and `AiRecommendation` was the policy recommendation text, even though the upstream was a valid, policy-compatible response.
- **After:** the validated upstream values are preserved: `DetectionResult` = `"Inconclusive — clinical model not validated"`, `ConfidenceScore` in the DTO = null (never fabricated), `DetectionDetails` = the upstream details (contains `"mode":"research_preview"`, `"clinical_inference":false`), `AiRecommendation` = the upstream recommendation. The policy gate was applied exactly once (it kept the compatible candidate).

**Example 2 — upstream with clinical claims (unapproved payload).**

Synthetic upstream:

```json
{"result":"Private diagnosis","confidence":0.999,
 "details":{"module":"skin","clinical_inference":true,"clinical_approved":true,"private":"private-patient"},
 "recommendation":"Take private-drug","next_scan_days":1}
```

- **Before and after:** fail closed to the policy. `DetectionResult` = `"Inconclusive — clinical model not validated"`, confidence 0 / DTO null, `DetectionDetails` = policy JSON (contains no `"private"`), `AiRecommendation` = policy recommendation (contains no `"private-drug"`), `NextScanDays` null. No scan is persisted with the unapproved values.

**Example 3 — upstream with an invalid confidence (0.9).**

Synthetic upstream: same as Example 1 but `"confidence":0.9`.

- **After:** the candidate is not policy-compatible (confidence ≠ 0) → the release policy result is returned; the upstream details/recommendation are discarded. The policy is still fail-closed.

**Example 4 — upstream violating the contract (missing `details`, wrong `module`, non-JSON).**

- `RunInferenceAsync` throws `HttpRequestException` → `ScanService` marks the scan `Failed`, records audit error `scan_processing_failed`, and the exception propagates (existing behavior, unchanged).

**Verified — DTO/API contract after the fix:** the API response `ScanResultDto` (serialized with camelCase, see `ScanResultDtoSerializationUsesCamelCaseContract`) still exposes `id`, `scanType`, `status`, `imageUrl`, `detectionResult`, `confidenceScore` (null), `detectionDetails`, `aiRecommendation`, `nextScanRecommendation`, `nextScanDate`. The final user response matches the validated backend response for policy-compatible upstreams; for unapproved/invalid upstreams it matches the fail-closed policy.

---

## 11. Current model-taxonomy discrepancy with the proposal

**Verified — proposal (as provided):** five-class skin taxonomy: Melanoma, BCC, BKL, NV, Eczema; binary anemia; five-stage wound classifier: Fresh, Granulating, Infected, Chronic, Healed; plus EfficientNet/YOLO/transfer learning and inconclusive for low confidence.

**Verified — current research taxonomies (from `ai-server\services\skin_inference.py`):

- Supported versions: `4class`, `6class` (line 16).
- Model version map: `4class` → `skin-4class-v0.4-champion`, `6class` → `skin-6class-v0.3-champion` (lines 19-21).
- Member blueprints: `skin-4class-convnext-small-384`, `skin-4class-dinov2-280`, `skindisnet-v4-v2-goldilocks` (lines 22-38).
- Prediction enforces: probabilities sum to 1, abstention below threshold, `selected_tau` logit adjustment, `calibration_temperature` scaling, TTA via input flip.
- The `SkinTriageResponse` validation model enforces probability sums ≈ 1, confidence = max probability, abstention consistent with threshold, and `clinical_approved: Literal[False]`.

**Verified — no mapping was created or changed:**

- No code maps proposal classes (Melanoma/BCC/BKL/NV/Eczema) to the current four-class/six-class research taxonomies.
- No taxonomy, checkpoint, or calibration files were modified in this task.

**INFERENCE / owner decision required:** reconciling the proposal's five-class taxonomy with the current four-class and six-class research taxonomies is a major product/model decision and was explicitly deferred.

---


## 12. Changes implemented

**Modified files (exact):**

| # | File | Change |
|---|---|---|
| 1 | `backend\MediScan.Infra\External\RecommendationService.cs` | Added disabled-by-default gate (`IsRecommendationServiceEnabled`, lines 27-31); gates at lines 40, 111, 181; removed "HIPAA-compliant" from the system prompt (lines 43-46). Feature code otherwise preserved. |
| 2 | `backend\MediScan.API\Program.cs` | Line 252: Swagger description no longer claims HIPAA awareness. |
| 3 | `backend\MediScan.Core\Entities\PatientConsent.cs` | Line 12: removed HIPAA-requirement comment. |
| 4 | `backend\MediScan.Core\Services\ClinicalScanPolicy.cs` | Added `IsPolicyCompatible` (lines 32-45), `Resolve` (lines 50-55), `ClaimsClinicalApproval` (lines 57-76); `ForCurrentRelease` (lines 16-25) unchanged. |
| 5 | `backend\MediScan.Infra\External\AiInferenceService.cs` | Extracted `ParseUpstreamResponse` (lines 81-113); `RunInferenceAsync` now returns the validated upstream candidate passed through `ClinicalScanPolicy.Resolve` (line 70). |
| 6 | `backend\MediScan.Core\Services\ScanService.cs` | `CreateScanAsync` (lines 72-80) captures the AI result and applies the policy gate exactly once; `MapToDto` (lines 201-226) maps stored values through the same gate (line 217). |
| 7 | `backend\MediScan.Tests\RecommendationServiceContainmentTests.cs` | New (5 tests). |
| 8 | `backend\MediScan.Tests\ScanPipelinePolicyTests.cs` | New (4 tests). |

**Unchanged (preserved on purpose):** all controllers, all routes, frontend screens, `IRecommendationService` interface, `RecommendationService` method bodies (when enabled), `ClinicalScanPolicy.ForCurrentRelease`, storage/normalization services, doctor/admin services, AI-server code, Dockerfiles, CI workflows.

---

## 13. Feature-preservation checklist

**MOBILE (preserved — verified by code, no changes made):**
- Authentication: register/login/OTP, password reset, Google sign-in/link — untouched.
- Camera capture, gallery upload, image validation — untouched.
- Skin screening, anaemia screening, wound screening, results, confidence and uncertainty, urgency guidance, non-diagnostic advice, scan history, consent — code paths untouched; scan result presentation now matches the validated backend response (section 10).
- Doctor: authentication, assigned patients, referral workflow, scan review (metadata access preserved), audit logging — untouched.

**ADMIN (preserved):**
- Authentication, user management (status/role), doctor management code, administrative controls, audit history, application health/status — untouched. One defect fixed: audit `totalCount` still uses the in-memory count (section 15) — unchanged in this task.

**AI (preserved):**
- Existing four-class skin models, six-class skin model, single-model mode, ensemble mode, checkpoint loading, model identity validation, calibration, abstention — untouched (ai-server code unchanged).
- Future anaemia/wound module integration scaffolding — untouched.
- New: the .NET scan pipeline now propagates policy-compatible upstream responses instead of discarding them; fail-closed behavior for unapproved/invalid upstreams retained.

**SYSTEM (preserved):**
- .NET 9 gateway, FastAPI inference service, React Native/Expo client, SQLite/PostgreSQL persistence, secure image storage, consent, audit logging, structured recommendation interface (code preserved; disabled by default).

**Recommendation feature (preserved per requirement):**
- The GPT-4o recommendation implementation (prompts, JSON contract, fallbacks) is preserved, but external calls are disabled by default.

---


## 14. Authentication migration design (Part C — design only, no code changes)

**Verified — current state (unchanged):**

- .NET issues JWT access tokens with a security-stamp claim; validation rejects tokens whose stamp no longer matches (`backend\MediScan.API\Program.cs:72-100`).
- Refresh tokens are rotated (old revoked, new inserted), stored as SHA-256 hashes, reuse-detected, capped at 5 per user (`backend\MediScan.AuthService`/`AuthService.cs:84-116, 221-235`).
- Access-token lifetime: 60 minutes (`appsettings` JWT expiry).
- Web admin stores the admin JWT in `localStorage` (`apps\web-admin\src\services\api.ts:4,13,22,29-31`) and has no refresh flow; on 401 it clears the token and redirects to `/login`.
- Mobile stores tokens in SecureStore on native / sessionStorage on web (`apps\mobile\src\utils\secureStorage.ts`), with a 401→refresh queue with single-flight and race protection.

**Design recommendation (owner decision required before implementation):**

1. **Storage migration:** move the web admin to httpOnly, Secure cookies. Keep the existing REST API contract (Authorization: Bearer JWT) for mobile; for the web admin, send the access token via cookie (`SameSite=Strict` at minimum, `Secure` in production) instead of localStorage. This removes XSS token-theft exposure.
2. **Token lifetimes:** keep short-lived access tokens (e.g., 15 minutes) and introduce rotating refresh tokens with a longer (e.g., 30 days) lifetime. Refresh tokens must be stored server-side (hashed), rotated on use, reuse-detected, and revocable (logout/role/status change revokes all sessions for the user, as admin role changes already do).
3. **CSRF:** with cookie auth, require `SameSite=Strict` (or Lax + custom header check). Avoid `AllowCredentials` with `*` origins; configure explicit allowed origins (the existing production validation in `ProductionConfiguration` enforces explicit HTTPS origins).
4. **CORS/credentials:** the API must not use wildcard origins with credentials; existing per-surface CORS rules (localhost only in dev) must be preserved for the internal .NET↔FastAPI call.
5. **Logout/session invalidation:** on logout, clear the access cookie and revoke refresh tokens (reuse the existing refresh-token revocation path).
6. **Mobile compatibility:** keep SecureStore storage and the existing refresh queue; mobile can adopt the same refresh endpoint. Native apps are not subject to the web admin's localStorage exposure.
7. **Existing-session migration:** existing JWTs in localStorage remain valid for their remaining lifetime; a silent token refresh for the web admin can reuse the existing `/auth/refresh` endpoint (which exists in the backend) without breaking API contracts.
8. **API backward compatibility:** keep all current endpoints and the Bearer-token contract for mobile; the web admin change is client-side storage only.

**Owner decision required (section 20).**

---

## 15. Doctor/admin workflow assessment

**Verified — doctor access to scan metadata vs image bytes (Part D investigation):**

- `DoctorService.GetPatientScansAsync` (line 208) and `GetPatientScanAsync` (line 231) call `VerifyConsentAsync` (line 241) requiring an active, unexpired, non-revoked consent between the requesting doctor and the patient.
- The DTOs returned for doctor-scoped patient scans expose scan metadata (result text, dates) but not image bytes.
- `MediaController.Get` (`backend\MediScan.API\Controllers\MediaController.cs:13-21`) requires the requesting user to own the scan (`ScanRecords.AnyAsync(s => s.UserId == userId && s.ImageBlobName == blobName)`), so a consenting doctor cannot fetch image bytes. The mobile doctor scan screen does not render images.
- Classification: **Intentional architectural boundary** (consent governs metadata; ownership governs image bytes). No image access was added or weakened in this task.

**Verified — admin audit `totalCount` (defect, not fixed in this task):**

- `AdminController` line 319: `var total = logs.Count; // simplified — would need COUNT query for exact total`. Admin audit pagination totals are therefore wrong for pages beyond the first.

**Verified — admin acting-admin security checks (unchanged):**

- Acting-admin security-stamp check (`AdminController.cs:240-246`), last-admin protections (lines 185-188, 216-217).

**Verified — Redis (declared but unused):**

- `backend\MediScan.Infra\MediScan.Infra.csproj:19` references `StackExchange.Redis 2.8.41`; no backend `.cs` code uses Redis. Declared in `docker-compose.yml` as a service. No Redis usage was introduced.

---


## 16. Security review (Part F)

**Verified — no patient information in logs:**

- Audit logging (`AuditService.LogAsync`) records action, entity type/id, user id, old/new values, success, error message, IP address, user agent (`backend\MediScan.Infra\Repositories\AuditService.cs:17-39`; `AuditLog` entity fields). Scan/audit tests assert no medical payload in logs (`ScanBoundaryTests.PersistenceAndFailureAuditNeverContainUnapprovedMedicalPayloads`).
- No log statement in the modified files logs prompts, patient context, medical history, or personal information.

**Verified — no external GPT request while disabled:**

- Gate `IsRecommendationServiceEnabled()` (RecommendationService.cs:30) plus regression tests with a call-counting mock handler (`CallCount == 0`).

**Verified — no secrets in source code:**

- Secrets are supplied via configuration/env (`.env.example` template only). No hardcoded secrets were introduced.

**Verified — no unsafe error responses:**

- `ExceptionMiddleware` maps exceptions to sanitized JSON (no exception/message leakage); unhandled → generic 500. FastAPI global handler returns a fixed 500 payload (`ai-server\main.py:104-117`).

**Verified — no path traversal:**

- `LocalStorageService` sanitizes file names (lines 83-93) and rejects path traversal/reparse points (lines 95-115).

**Verified — no unsafe pickle deserialization:**

- AI server member loading uses `torch.load(..., weights_only=True)` (verified during the earlier audit of `services\skin_inference.py` `_load_member`).

**Verified — no unauthorized image access:**

- `MediaController` ownership check (lines 16-19) unchanged; image bytes remain owner-only.

**Verified — JWT/RBAC enforcement unchanged:**

- Auth, role policies, security-stamp validation, refresh rotation untouched.

**Verified — no false HIPAA-compliance assertion:**

- All backend `.cs` files checked: no "HIPAA" remains (grep across `backend/**/*.cs`). The three removed claims are listed in section 12.

**Maintained:**

- `clinical_approved=false` everywhere (policy, AI server models, response models) and research-only status disclaimers.

---


## 17. Exact modified files and line references

**Modified files:**

1. `backend\MediScan.Infra\External\RecommendationService.cs`
   - Lines 27-31: gate comment + `IsRecommendationServiceEnabled()`.
   - Line 40: gate in `GetScanAdviceAsync` (line 34).
   - Lines 43-46: system prompt (HIPAA claim removed).
   - Lines 48-55: user prompt still embeds patient context (gated off).
   - Line 111: gate in `AnalyzePrescriptionSafetyAsync` (line 106).
   - Line 181: gate in `EnrichDrugInfoAsync` (line 179).
   - Lines 196-214: `CallGptAsync` (Azure OpenAI request; unchanged).
2. `backend\MediScan.API\Program.cs`
   - Line 252: Swagger description.
3. `backend\MediScan.Core\Entities\PatientConsent.cs`
   - Line 12: comment.
4. `backend\MediScan.Core\Services\ClinicalScanPolicy.cs`
   - Lines 16-25: `ForCurrentRelease`.
   - Lines 32-45: `IsPolicyCompatible`.
   - Lines 50-55: `Resolve`.
   - Lines 57-76: `ClaimsClinicalApproval`.
5. `backend\MediScan.Infra\External\AiInferenceService.cs`
   - Lines 34-76: `RunInferenceAsync`; line 70: `return ClinicalScanPolicy.Resolve(candidate, scanType);`.
   - Lines 81-113: `ParseUpstreamResponse`.
6. `backend\MediScan.Core\Services\ScanService.cs`
   - Lines 72-80: capture `aiResult` (line 73) and apply `ClinicalScanPolicy.Resolve` (line 75).
   - Lines 201-226: `MapToDto`; line 217: `var result = ClinicalScanPolicy.Resolve(candidate, scan.ScanType);`.
7. `backend\MediScan.Tests\RecommendationServiceContainmentTests.cs` (new, 5 tests).
8. `backend\MediScan.Tests\ScanPipelinePolicyTests.cs` (new, 4 tests).

**Unchanged files relied upon (evidence):** `backend\MediScan.Core\Interfaces\IRecommendationService.cs:24-40`; `backend\MediScan.Core\Interfaces\IAiInferenceService.cs:5-17`; `backend\MediScan.Core\DTOs\Scan\CreateScanDto.cs:6-37`; `backend\MediScan.Core\Entities\ScanRecord.cs:22-44`; `backend\MediScan.API\Controllers\ScanController.cs:25-48`; `backend\MediScan.API\Controllers\MediaController.cs:13-21`; `backend\MediScan.Core\Services\DoctorService.cs:208-241`; `backend\MediScan.API\Controllers\AdminController.cs:319`; `ai-server\main.py:75-76,120-123,134`; `ai-server\routers\screening_preview.py:8-38`.

---


## 18. Test commands and actual results

**Commands executed (all build/test output and logs under `C:\Users\User\AppData\Local\Temp\opencode`):**

1. `dotnet build MediScan.Tests/MediScan.Tests.csproj --nologo` — succeeded, 0 warnings, 0 errors.
2. Focused run:
   `dotnet test MediScan.Tests/MediScan.Tests.csproj --no-build --nologo --filter "FullyQualifiedName~ScanBoundary|FullyQualifiedName~ScanReadAudit|FullyQualifiedName~ScanPipelinePolicy|FullyQualifiedName~RecommendationServiceContainment"`
   → **Passed: 21, Failed: 0, Skipped: 0, Total: 21** (12 pre-existing scan tests + 9 new tests).
3. Full suite:
   `dotnet test MediScan.Tests/MediScan.Tests.csproj --nologo`
   → **Passed: 123, Failed: 0, Skipped: 5, Total: 128**.
   - The 5 skipped are `MediScan.Tests.PostgresIntegrationTests` (require a live PostgreSQL; skipped in this environment, matching the pre-existing baseline).
   - New tests: `RecommendationServiceContainmentTests` (5) and `ScanPipelinePolicyTests` (4).

**New test coverage (synthetic data, no real patient images, no SCIN data, no external calls):**

- Disabled recommendation mode never calls the provider (mock handler `CallCount == 0`), for all three recommendation methods.
- Enabled without Azure configuration still skips the provider (graceful degradation preserved).
- Policy-compatible upstream result is preserved (detection text, confidence 0, upstream details containing `mode: research_preview`, upstream recommendation).
- Upstream with invalid confidence (0.9) fails closed to the policy (upstream details discarded).
- `ScanService` persists policy-compatible upstream values and the fetched DTO surfaces them.
- `ScanResultDto` camelCase serialization contract (id, detectionResult, confidenceScore).
- Pre-existing tests (unchanged) cover: upstream clinical claims cannot override the policy; invalid/missing/mismatched upstream metadata fails closed; scan persistence/audit never contain unapproved payloads; historical unvalidated values are not displayed as clinical claims.

---


## 19. Remaining risks

1. **Strict policy-compatibility rule:** any future upstream result that is not exactly the release policy result (different detection text, non-zero confidence, next-scan guidance, or details claiming clinical approval) is discarded in favor of the policy. A future model-backed result (e.g., real probabilities from the skin triage) would need a new policy decision before it can be surfaced. (INFERENCE)
2. **RecommendationService remains registered in DI** (`Program.cs:229`); enabling it would transmit patient context (age, gender, medical history) to the external Azure OpenAI endpoint. Requires legal/privacy/contractual approval and owner decision. (Owner decision)
3. **Web-admin JWT in localStorage** with no refresh flow (unchanged; design-only per Part C). (Owner decision)
4. **Admin audit `totalCount`** uses in-memory count (AdminController.cs:319) — wrong totals for pages beyond the first. (Defect, not fixed in this task)
5. **Redis** declared (package + compose) but unused.
6. **Legacy FastAPI routers** (`skin.py:81`, `eye.py:127`, `wound.py:101`, `tongue.py:164`, `posture.py:100`, `anemia.py:65`) exist but are not mounted (`ai-server\main.py:75-76,120-123,134`).
7. **Taxonomy discrepancy** between the proposal's five-class skin taxonomy and the current four-class/six-class research taxonomies (section 11).
8. **No end-to-end cross-surface tests** (mobile ↔ .NET API ↔ FastAPI) were found.
9. **Doctor image access** remains owner-only (intentional boundary, section 15).

---


## 20. Owner decisions

Required decisions (none were made unilaterally):

1. Whether to enable `Recommendation:Enabled` (opt-in) for the GPT-4o recommendation feature, and under which privacy/legal review.
2. Whether to keep, mount, or delete the unmounted legacy FastAPI routers.
3. Whether to correct the admin audit `totalCount` (COUNT query) in a separate task.
4. Whether doctor-scoped patient scan metadata may include image access (current: metadata only).
5. Whether the web-admin authentication migration to httpOnly cookies (Part C design) should be scheduled.
6. Whether the strict policy-compatibility rule should be revisited to allow future model-backed results (four-class/six-class triage) to surface.

---


## 21. Next recommended milestone

1. Owner decision on the RecommendationService enablement and the web-admin authentication migration (items 1 and 5 above).
2. Fix the admin audit `totalCount` with a COUNT query (small, independent).
3. Add cross-surface contract tests (mobile ↔ .NET API ↔ FastAPI) using synthetic data.
4. Revisit the scan result policy design so future model-backed results (4-class/6-class skin triage) can be surfaced without weakening the fail-closed default.
5. Resolve the taxonomy reconciliation (proposal five-class vs current four/six-class) with the project owner.
6. SCIN acquisition finalization and governance review (external, independent).

---

*End of report.*
