# MediScan-AI — Model & Verification Tracker

**Snapshot date:** 31 December 2026 (supersedes the 30 December 2026 snapshot)<br>
**Project:** MediScan-AI (final-year project, 2025–2028)<br>
**Scope:** Skin five-class model evidence, safe evaluator readiness, and anaemia/wound workstream status.<br>
**Status convention:** `PASS` / `COMPLETED` means the stated check or run was completed and evidence was reported; `NOT RUN` / `NOT ESTABLISHED` means no completed result or clinical approval is asserted. Historical states are labelled explicitly and are distinct from the current 31 December snapshot.

---

## 1. Executive status (31 December 2026)

| Work item | Current state | What this state means |
|---|---|---|
| EfficientNet-B3 skin model | **COMPLETED — FIXED SECONDARY COMPARISON** | Training and validation reproduction completed; best checkpoint at epoch 39. Retained as a fixed secondary comparison baseline after the full three-model validation comparison. |
| MobileNetV3-Large full 60-epoch run | **COMPLETED — CURRENT LEADING VALIDATION CANDIDATE** | Kaggle kernel v2 completed training; early stopped at epoch 51/60, best epoch 41. Highest validation macro-F1 among the three full baselines. This is a validation-only research ranking, not a final clinically validated winner. |
| ResNet-50 full 60-epoch run | **COMPLETED — FIXED SECONDARY COMPARISON** | Kaggle kernel v1 completed 60/60 epochs; best epoch 59. Remote and local artifact verification passed. Retained as a fixed secondary comparison baseline. |
| Validation-only three-model comparison | **COMPLETED** | Full baselines compared on the same validation split and provenance; MobileNetV3-Large ranks first by macro-F1. Comparison is validation-only; no test data used. |
| Safe checkpoint loader and locked-test evaluator | **IMPLEMENTED + VERIFIED — TEST SEALED** | Safe loading, strict metadata/state validation, image/file hash checks, deterministic CPU FP32 inference, and atomic output validation are implemented and tested. Real `test.csv` and test images were not accessed. |
| Protocol freeze and one-time locked-test readiness | **NOT RECORDED — KEEP TEST SEALED** | No locked-test protocol freeze or final test evaluation is recorded in this snapshot. Freeze and document the evaluation protocol before the one-time test evaluation. |
| Held-out test evaluation | **NOT RUN — KEEP SEALED** | Do not use test data for training, early stopping, selection, threshold tuning, calibration, or reporting a final result until the proper freeze and one-time evaluation process is followed. |
| Clinical validation | **NOT ESTABLISHED** | Current results are image-level research results on dataset-provided folder labels, not evidence of clinical diagnostic performance or patient-independent generalization. |

**Current decision:** MobileNetV3-Large is the current leading validation candidate by macro-F1 on the shared validation split. EfficientNet-B3 and ResNet-50 remain fixed secondary comparisons. No model is declared a final clinically validated winner, and the sealed test set has not been evaluated.

**Dataset and interpretation caveat:** All three full runs used the same validation split and provenance. Labels remain dataset-provided folder labels and are not independently clinically verified; patient/lesion identifiers are unavailable and the split is image-level.

## 2. Skin five-class full-run results

### 2.1 EfficientNet-B3 — completed evidence (fixed secondary comparison)

**Run:** `effnet_b3_seed42_fp32val_20261228_164228_e1aaae4c`<br>
**Architecture:** EfficientNet-B3, ImageNet1K V1 pretrained<br>
**Input:** 300 × 300<br>
**Training:** batch size 32, seed 42, FP16 mixed-precision training; FP32 validation<br>
**Training outcome:** early stopped at epoch 49; best checkpoint at epoch 39.

#### Best reported validation results

| Metric | Result |
|---|---:|
| Validation accuracy | 96.4018% |
| Balanced accuracy | 94.8835% |
| Macro precision | 95.95% |
| Macro recall | 94.8835% |
| Macro-F1 | 95.3645% |
| Macro OvR ROC-AUC | 0.9819 |
| Macro average precision | 0.9588 |
| Brier score | 0.06945 |
| ECE (15 bins / ECE15) | 0.07534 |

**Checkpoint:**<br>
`D:\MediScan-Experiments\ProposalFiveClass\final-recovery\verified-extracted\best_model.pth`

**SHA-256:**<br>
`092aa91ff401d634e14547298f93d268f5bd8c0e2cd316de1e0ce34a0dfe9d15`

**Completed verification reported:** checkpoint safely loaded and strict state-dict load verified; recovery ZIP checksum and all 9 expected artifacts verified; validation reproduction processed all 2,668 validation images and reproduced the classification metrics/confusion matrix (only a tiny loss discrepancy was noted); error-analysis package generated with 96 validation errors for review.

**Validation reproduction folder:**<br>
`D:\MediScan-Experiments\ProposalFiveClass\validation-reproduction-final-20261229-185713`

**Error-analysis folder:**<br>
`D:\MediScan-Experiments\ProposalFiveClass\validation-error-analysis-20261229`

**Current role and limits:** EfficientNet-B3 is a completed, technically verified research checkpoint with reproduced validation evidence, retained as a fixed secondary comparison baseline. It is not the current leading validation candidate by macro-F1 and is not a clinically validated model. Its scores must not be reported as clinical diagnostic accuracy.

### 2.2 MobileNetV3-Large — full 60-epoch baseline (current leading validation candidate)

**Kaggle kernel:** `muhammadbilal561/mediscan-ai-full-mobilenetv3-large-60ep`<br>
**Version:** v2<br>
**Kernel ID:** `156369830`<br>
**Training outcome:** completed successfully; early stopped at epoch 51/60; best checkpoint at epoch 41.

**Kaggle terminal status note:** Kaggle reported terminal status `ERROR` because of a post-training verifier failure, not a training failure. Local artifact verification subsequently passed; training completed successfully. Do not describe this as a failed training run.

#### Best reported validation results

| Metric | Result |
|---|---:|
| Validation loss | 0.468552 |
| Accuracy | 0.968141 (96.8141%) |
| Balanced accuracy | 0.962974 (96.2974%) |
| Macro precision | 0.963404 (96.3404%) |
| Macro recall | 0.962974 (96.2974%) |
| Macro-F1 | 0.963171 (96.3171%) |

**Best checkpoint:**<br>
`D:\MediScan-Experiments\ProposalFiveClass\kaggle-runs\20261230_full_baselines\verified_downloads\mobilenet_v3_large_full_20261230_175908Z_v2\runs\full_mobilenet_v3_large_60ep_20261230_175908Z\best_model.pth`

**Best checkpoint SHA-256:**<br>
`7af984d23d4313eadc7f2527d606585123f7ff4f4ee6563e6e74c3e6de3c47c4`

**Recovery archive SHA-256:**<br>
`bb0404806a40e5cf2c3a4984ea9bba00e54dfdeeb4574e5ca80e588babc0255c`

**Current role and limits:** MobileNetV3-Large ranks first by macro-F1 on the shared validation split and is the current leading validation candidate. It is not a final clinically validated winner. Only the metrics reported above are asserted in this snapshot; unlisted discrimination/calibration metrics are not invented here.

### 2.3 ResNet-50 — full 60-epoch baseline (fixed secondary comparison)

**Kaggle kernel:** `muhammadbilal561/mediscan-ai-full-resnet-50-60ep`<br>
**Version:** v1<br>
**Kernel ID:** `156487043`<br>
**Training outcome:** completed 60/60 epochs; best checkpoint at epoch 59.

#### Best reported validation results

| Metric | Result |
|---|---:|
| Validation loss | 0.461848 |
| Accuracy | 0.968141 (96.8141%) |
| Balanced accuracy | 0.962011 (96.2011%) |
| Macro precision | 0.961492 (96.1492%) |
| Macro recall | 0.962011 (96.2011%) |
| Macro-F1 | 0.961749 (96.1749%) |

**Best checkpoint:**<br>
`D:\MediScan-Experiments\ProposalFiveClass\kaggle-runs\20261230_full_baselines\verified_downloads\resnet50_full_v1_20261231_071132Z\runs\full_resnet50_60ep_20261231_035428Z\best_model.pth`

**Best checkpoint SHA-256:**<br>
`f2344fd0a84c79a82e83f9a8a25e232ae571093fddb6860a64079321023df61c`

**Recovery archive SHA-256:**<br>
`3dadb46da089cc71236f2494be455bde53e2405dcb03ef4625b85f0df19b1633`

**Verification:** remote and local artifact verification passed.

**Current role and limits:** ResNet-50 is a completed full baseline and fixed secondary comparison. Its validation ordering is below MobileNetV3-Large by macro-F1. Only the metrics reported above are asserted in this snapshot; unlisted discrimination/calibration metrics are not invented here.

### 2.4 Validation-only three-model comparison and selection status

**Comparison report:**<br>
`D:\MediScan-Experiments\ProposalFiveClass\kaggle-runs\20261230_full_baselines\validation_comparison_full_60ep_final_20261231_152036Z\VALIDATION_COMPARISON_REPORT.md`

**Protocol consistency:** All three models used the same validation split and provenance. No test data was used for model selection, threshold tuning, or calibration.

| Rank by validation macro-F1 | Model | Validation macro-F1 | Current role |
|---:|---|---:|---|
| 1 | MobileNetV3-Large | 0.963171 (96.3171%) | Current leading validation candidate |
| 2 | ResNet-50 | 0.961749 (96.1749%) | Fixed secondary comparison |
| 3 | EfficientNet-B3 | 0.953645 (95.3645%) | Fixed secondary comparison |

**Interpretation limits:** The ranking is a validation-only research result on dataset-provided, not independently clinically verified labels, using an image-level split without patient/lesion identifiers. It does not establish patient-independent performance or clinical diagnostic validity, and it is not a final clinically validated winner.

## 3. Historical 30 December 2026 evidence (preserved for provenance)

The following records reflect the earlier 30 December snapshot. Their queue states are superseded by the completed 31 December results in Section 2.

### 3.1 MobileNetV3-Large and ResNet-50 one-epoch pilots

**Pilot handoff/run:** `muhammadbilal561/mediscan-ai-baseline-smoke-and-one-epoch-pilots`<br>
**Reported Kaggle state:** COMPLETE.<br>
**Local artifact folder:**<br>
`D:\MediScan-Experiments\ProposalFiveClass\kaggle-baseline-pilots\completed_run_20261230_152931`

**Technical checks reported as passed:**

- All 24 expected artifacts downloaded; sizes matched the report; no partial files remained.
- Six smoke checks passed for each architecture: train/validation CSV schema and paths, no train-validation overlap, RGB loading/transforms, model forward pass, and loss computation.
- Both one-epoch pilots completed (390 global steps each) and checkpoint validation passed.
- Checkpoints loaded safely with `weights_only=True`; epoch/global-step metadata, five classes, and finite tensor values were checked.
- Recovery ZIP CRCs passed; all 10 expected archive members were present; internal SHA256SUMS and file hashes matched local files.
- Cross-artifact consistency checks passed: 85/85.
- Test isolation confirmed: the run referenced train and validation CSVs only; `test.csv` was not accessed and no test metrics were produced.

| Model | Pilot checkpoint sizes | Pilot result |
|---|---:|---|
| MobileNetV3-Large | 36,100,739 bytes (`best_model.pth` and `last_checkpoint.pth`) | Safe load passed; epoch 1; global step 390; 5 classes; finite values. |
| ResNet-50 | 282,706,545 bytes (`best_model.pth` and `last_checkpoint.pth`) | Safe load passed; epoch 1; global step 390; 5 classes; finite values. |

**Important:** the pilot run proved the pipelines could execute and save recoverable checkpoints. One epoch was not a meaningful accuracy comparison and did not satisfy the full baseline experiment; the full 60-epoch runs later superseded these pilots for selection evidence.

**Verification report files:**
- `D:\MediScan-Experiments\ProposalFiveClass\kaggle-baseline-pilots\completed_run_20261230_152931\local_artifact_verification.md`
- `D:\MediScan-Experiments\ProposalFiveClass\kaggle-baseline-pilots\completed_run_20261230_152931\local_artifact_verification.json`

### 3.2 Historical full-run queue state (superseded)

- **MobileNetV3-Large 60-epoch run (historical 30 Dec state):** previously reported as `QUEUED — private Kaggle T4` for kernel version v1; no completion evidence existed in that snapshot. This was superseded by the completed v2 run (kernel ID `156369830`) recorded in Section 2.2.
- **ResNet-50 60-epoch run (historical 30 Dec state):** previously reported as `READY — NOT LAUNCHED`, intended to launch after MobileNetV3-Large verification. This was superseded by the completed v1 run (kernel ID `156487043`) recorded in Section 2.3.
- **Final model selection (historical 30 Dec state):** previously `PENDING` while full baselines were incomplete. The validation-only comparison is now complete; MobileNetV3-Large is the leading validation candidate, while final clinical/test claims remain unestablished.

### 3.3 Comparison and freeze principles retained

The agreed comparison principles remain:

- Use the same fixed train/validation split (seed 42), five-class mapping, evaluation code, and reported metric definitions.
- Compare full-run best checkpoints only; do not compare one-epoch pilot metrics with full baseline results as if equivalent.
- Select using validation evidence only and document the rationale; retain the other models as fixed secondary comparisons.
- Do not use the sealed test split for training, early stopping, selection, threshold tuning, or calibration.
- Before one-time test evaluation, freeze the selected checkpoint, configuration, class order, preprocessing, and inference code; record hashes and evaluation provenance.
- Keep clinical validation as a separate future requirement; the current folder labels and image-level split do not support a clinical claim.

## 4. Safe checkpoint loader and locked-test evaluator (completed technical work)

**Completed files:**
- `ai-server/proposal_five_class/safe_checkpoint.py`
- `ai-server/scripts/evaluate_five_class_locked_test.py`
- `ai-server/tests/test_evaluate_five_class_locked_test.py`

**Implemented and verified technical controls:**

- Safe loading uses `torch.load(..., weights_only=True)` only; there is no unsafe pickle fallback.
- Strict state-dict loading, architecture/class metadata checks, finite tensor checks, and checkpoint integrity verification are implemented.
- The evaluator supports EfficientNet-B3, MobileNetV3-Large, and ResNet-50.
- Locked-test CSV and input image SHA-256 hashes are checked before inference.
- Evaluation is deterministic CPU FP32 (`eval()` / no-grad), with no threshold tuning or model selection using test data.
- Output artifacts are validated and published atomically; incomplete temporary output is cleaned up on failures.
- Latest complete test suite: **302 passed, 1 skipped, 11 warnings**.
- Ruff and syntax checks passed.
- All three real best checkpoints were safely loaded and strict/bitwise checked; synthetic forward passes passed.
- Real `test.csv` and real test images were not accessed.

**Test isolation status:** The test set remains sealed. Final test evaluation has not taken place; do not run the evaluator against real test data or claim a final test result until the frozen evaluation protocol is documented and the one-time evaluation is performed.

## 5. Anaemia and wound workstreams — readiness conclusions preserved

Neither the anaemia nor the wound workstream is portrayed as a completed clinical model.

### Anaemia

- Valid supervised training requires suitable conjunctiva/lower-eyelid images, paired same-person Hb/CBC ground truth, and verified patient/session identifiers.
- Existing anaemia image-level pilot results are not patient-independent and are not clinically validated.
- The required paired data and verified identifiers are not yet established; the workstream remains not ready for model finalization or clinical claims.

### Wound

- Wound work requires verified healing-stage labels, patient-grouped splits, and trustworthy scale/reference calibration.
- Until a calibrated scale is available, area measurements must remain uncalibrated; do not invent cm² measurements.
- Healing-stage labels, patient-grouped splits, and scale calibration are not yet established; the workstream remains not ready for model finalization or clinical claims.

## 6. Research code and data-readiness checks

- Latest complete research test suite: **302 passed, 1 skipped, 11 warnings** (supersedes the earlier 30 December snapshot's 277 passed, 1 skipped).
- Ruff and syntax checks on the changed safe-loader/evaluator files: passed.
- Anaemia/wound data-readiness additions: 21 new tests passed (retained from earlier checks).
- Earlier skin research test group: 26 passed (historical; superseded by the expanded suite).

These are software/data-contract checks, not proof that the anaemia or wound models are trained or clinically validated, and not proof of clinical validity for the skin models.

## 7. Repository safety and change control

- Protected original repository: `D:\MediScan\MediScan-AI` — never modify.
- Research worktree: `D:\MediScan\MediScan-AI-research`, branch `research/skin-experiments`.
- Delivery worktree: `D:\MediScan\MediScan-AI-delivery`, branch `Bilal`.
- Both repositories use `https://github.com/faizan03434/MediScan-AI`.
- Do not modify the mobile-app files already changed in the delivery worktree.
- Preserve all untracked research files and the existing notebook modification.
- Keep research changes in the research worktree; do not copy unverified checkpoints into the delivery app.
- This tracker update modifies only `docs/research/MEDISCAN_MODEL_TRACKER_2026-12-30.md`; no staging, commit, push, cherry-pick, merge, rebase, reset, or clean was performed.
- The corrected tracker is intended to be used later as a standalone documentation contribution in a feature branch based on `Bilal`, with a PR targeting `Bilal`. When preparing that future contribution, stage only the tracker file and preserve unrelated work; do not stage everything with `git add .`.

## 8. Current project decision log

| Date | Decision / evidence |
|---|---|
| 28–29 Dec 2026 | EfficientNet-B3 completed; best epoch 39; validation metrics/confusion matrix reproduced; checkpoint recovery and error-analysis checks passed. |
| 30 Dec 2026 | MobileNetV3-Large and ResNet-50 smoke tests and one-epoch technical pilots passed; 24 artifacts verified; 85/85 cross-checks passed; test split remained untouched. |
| 30 Dec 2026 (historical state) | MobileNetV3-Large 60-epoch kernel v1 was reported `QUEUED`; ResNet-50 60-epoch kernel was reported `READY — NOT LAUNCHED`; no full-run comparison existed yet. These states are superseded. |
| 31 Dec 2026 | MobileNetV3-Large full run completed (v2, kernel ID `156369830`; early stopped 51/60, best epoch 41, validation macro-F1 0.963171); Kaggle terminal `ERROR` was a post-training verifier failure while local verification passed. |
| 31 Dec 2026 | ResNet-50 full run completed 60/60 (v1, kernel ID `156487043`; best epoch 59, validation macro-F1 0.961749); remote and local artifact verification passed. |
| 31 Dec 2026 | Validation-only comparison report completed on the same validation split/provenance: MobileNetV3-Large first by macro-F1, followed by ResNet-50 and EfficientNet-B3. |
| 31 Dec 2026 | Safe checkpoint loader and locked-test evaluator implemented and verified: 302 passed, 1 skipped, 11 warnings; Ruff and syntax passed; all three real checkpoints strict/bitwise checked; synthetic forward passes passed; real test data remained sealed. |

**Last verified conclusion (31 December 2026):** MobileNetV3-Large is the current leading validation candidate by macro-F1 on the shared validation split; EfficientNet-B3 and ResNet-50 are fixed secondary comparisons. This is not a final clinically validated winner. The test set remains sealed and unevaluated, protocol freeze/approvals are not recorded here, clinical validation is not established, and the anaemia and wound workstreams remain not ready for model finalization.
