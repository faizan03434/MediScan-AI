# Patient-grouped conjunctiva segmentation, Phase 3C

Development research only. The [earlier segmentation study](ANEMIA_PHASE3.md) and [Hb experiments](ANEMIA_PHASE2.md) have different targets and captures. Nothing in this run enables clinical inference.

## Acquisition and grouping

[Valles et al. (2026), Mendeley v1](https://doi.org/10.17632/pvzy2yvk8s.1), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Keep the provider attribution and change notice with the private inputs. Respect participant privacy, the separate encoder terms and the original research scope. The complete ZIP digest remains a publisher declaration. Bounded byte ranges were verified at member level.

Of 202 annotated records, 193 are eligible. Seven are the original reservation, and one more belongs to an already reserved patient. Another annotated record duplicates a different visit's unannotated image with discordant Hb. Both duplicate records remain quarantined. No replacement test records. The separate Eyes-Defy-Anemia reserve is unrelated and unused.

Reuse all 73 Phase 3B development images. Twelve of the 13 new local originals also have remote receipts. The final array assembly used 86 local originals plus 107 verified remote derivatives. The private CPU job verified 119 publisher PNG digests, sizes, EXIF orientation and decoding, and emitted metadata-free 384-square RGB with new SHA-256s. Local checks cover the receipt, source table, visit linkage, COCO identifiers, bounds and mask quality. For a remote derivative, the publisher hash was checked on Kaggle. The original pixels are not claimed to be stored locally.

All visits stay with the provider patient ID. Preserve 33 training and 10 validation patients. Sort remaining patients by SHA-256 of the seed (42), a colon and the identifier, filling validation up to a rounded 20% of all patients. Reject original hash collisions and resized RGB duplicates. Counts are 155 images / 91 training patients and 38 images / 23 validation patients. Patient identity is provider-supplied. This is internal validation with earlier development-set selection.

## Reproduction

Use Python 3.11 with the existing project dependencies from ai-server. E denotes the private experiment root. V denotes a fresh experiment directory. The historical source metadata and original split pins in peru_expand.py are required. Never run a reserve through the trainer. Optional acquisition fixtures require a pinned development assignment.

1. Run `python -m anemia_research.peru_expand "$E" "$V"` for bounded, resumable acquisition. Alternatively generate `python -m anemia_research.peru_kaggle prepare "$E" "$V" "$OWNER" "$TAG"` for a private CPU kernel restricted to missing eligible PNG ranges. Submit the cpu-stage directory privately with Kaggle, retrieve its outputs into cpu-ready, and check the range report. Limit uploads to authorized private research. No raw patient table, clinical labels, original filenames, credentials, prior-model checkpoints or reserved examples belong in the upload.
2. Run the commands below. Omit --remote for all-local inputs. The package converts each image and original-resolution polygon raster to 384 square with bicubic and nearest interpolation respectively. The flat array bundle includes local anonymous group numbers, input integrity hashes, masks, RGB and pinned ImageNet initialization.
3. Use a new tag, check owner and visibility, then create the private dataset without --public. Confirm the server reports a private, ready dataset before pushing the private GPU kernel. The GPU kernel disables internet. It requires CUDA, records actual dependencies and device, and checks the complete input digest before fitting. Smoke mode is a single CPU optimizer step. No cross-device bit equality is assumed.

```bash
python -m anemia_research.peru_bundle "$E" "$V"
python -m anemia_research.peru_bundle "$E" "$V" --out "$V/dataset" --remote "$V/cpu-ready"
python -m anemia_research.peru_export "$V/dataset" "$V/kernel"
python "$V/kernel/train_roi.py" --data "$V/dataset" --out "$V/smoke" --smoke
python -m anemia_research.peru_kaggle metadata "$E" "$V" "$OWNER" "$TAG"
kaggle datasets create -p "$V/dataset" -t
# Check private visibility and ready status before the next command.
kaggle kernels push -p "$V/kernel" --accelerator NvidiaTeslaT4 -t 3600
kaggle kernels status "$REF"
kaggle kernels output "$REF" -p "$V/gpu-output"
python -m anemia_research.peru_replay "$E" "$V" "$V/replay3b"
python -m anemia_research.peru_replay "$E" "$V" "$V/replay3c" --artifacts "$V/gpu-output/results"
```

The export inlines the existing model definitions and pins the development manifest. The GPU run uses FP32, seeded AdamW (0.0004, weight decay 0.0001), batch 2, gradient clip 2, equal BCE and soft Dice loss, plateau scheduler (factor 0.5, patience 3), threshold 0.5, up to 30 epochs and stopping patience 8 with minimum improvement 0.002. Paired horizontal/vertical flips, rotation and zoom are sampled once for each training image with the prior training recipe. No colour jitter. Initialization is ImageNet MobileNetV3-Small, followed by end-to-end U-Net training. No warm start from the prior segmenter.

Phase 3B selected resolution on development validation. Its training code averaged pooled batch Dice, while its published evaluation used original-resolution masks. Phase 3C selects by mean per-image Dice at 384, avoiding dependence on validation batching. A matched replay at 384 distinguishes the old 16 validation images from the 22 added ones. The old model's historical 0.77855 and matched 0.77858 differ slightly. The patient summary first averages each patient's image scores. Overlay red denotes prediction only, green manual only, and yellow overlap.

For the feature check use the eight foreground features in models.preprocess on tight black-background regions. Comparing predicted foreground to its intersection with manual foreground isolates the effect of added pixels while holding missed tissue fixed. This does not identify every false-positive pixel as skin, establish capture equivalence, or validate Hb estimates.

## Results from the private run

Kaggle Tesla T4, Python 3.13.16, torch 2.11.0+cu130, torchvision 0.26.0+cu130, CUDA 13.0, NumPy 2.1.3, Pillow 13.0.0. Selected epoch 21, stopped at 29, 191 seconds including input verification and checkpoint replay. The local CPU smoke step was a technical test only.

| Validation group | Images | Patients | Phase 3B Dice | Phase 3C Dice |
| --- | ---: | ---: | ---: | ---: |
| Previous subset | 16 | 10 | 0.7786 | 0.7953 |
| Additional subset | 22 | 13 | 0.7761 | 0.8389 |
| Combined | 38 | 23 | 0.7772 | 0.8205 |

Phase 3C combined mean per-image IoU 0.7024, precision 0.8109, recall 0.8471 and zero empty predictions. Patient-mean Dice improved from 0.7836 to 0.8187, with 17 of 23 patient means higher. Resampling the 23 paired patient differences 10,000 times with replacement (NumPy default_rng, seed 42) gave a descriptive 95% interval of +0.0117 to +0.0601. This assumes independent provider IDs and fixed models. It excludes training variability and model-selection uncertainty. Both training and validation membership changed. This comparison does not isolate an effect of additional training data or measure generalization to the sealed cohort.

The lowest overlay (Dice 0.5802) shows a narrow band with the predicted region shifted toward the lid and missing both ends. The median-ranked example shows excess tissue along the margin. The highest example (0.9458) tracks the annotated contour closely. Keep these recognizable photographs and overlays private. On average, 18.91% of predicted pixels lay outside the manual reference, down from 22.18%. The mean absolute shift of region RGB channel means fell from 6.42 to 4.95 on the 0-255 scale. Removing false positives while holding misses fixed changed the means by 4.67. This is a development sensitivity result, not a calibrated Hb error.

The CPU replay matched all thresholded GPU masks for this run. No cross-device bitwise training reproducibility claim. All nine downloaded result files matched the output manifest. Preserve the following identities separately from the private data.

- Anonymous development manifest SHA-256 `8d2f24fd2414c81e5adbc72780c91a1869611a8b4c3ce6e98952df8aeadcddfd`
- Best checkpoint SHA-256 `8f2eca0af12acccb6836b795b90eeb10230f064fde98f1e1aa800e46b9e320c4`
- Output hash manifest SHA-256 `a884f3d0a52bd3507d25e3003a0a7e8ee71e8c86785adce3e1725a0c137900d4`

The existing ROI service loaded the pinned checkpoint separately on local CPU. Of the 38 development validation inputs at 384 square, 37 returned a usable region and one was rejected as implausible or fragmented. All 37 successful outputs matched the eight-feature preprocessing contract and produced a 3 x 380 x 380 tensor. The segmentation metric counts every example, including the one rejected by the stricter service. No patient-facing inference was enabled.

## Paired ROI-to-Hb development replay

This analysis uses the same Peruvian validation images that informed segmentation selection. The two colour heads were fitted separately on Eyes-Defy-Anemia development data. The [cross-site protocol](ANEMIA_PHASE2.md) names each fold by training site. EfficientNet-B4 measures embedding similarity only. It does not predict Hb here.

The replay checks the development bundle and private mapping digests, anonymous patient groups, split assignments and unique provider image identifiers. It joins the provider image table to the clinical table by patient, visit number and date, requiring the same finite positive Hb in both. The eight inputs are foreground RGB means and standard deviations, red minus green and red fraction after masking. This verifies the provider linkage without independently authenticating the laboratory measurements, patient identities or timing.

One of 38 images failed ROI checks. The paired set has 37 images in 22 of the original 23 provider patient groups. Each head sees both masks on each accepted image. The 74 comparisons reuse those images. All 38 linkages, paired head values and rejection outcomes matched the earlier development run.

| Training site | Manual MAE | Automatic MAE | Manual patient MAE | Automatic patient MAE | Mean absolute prediction shift |
| --- | ---: | ---: | ---: | ---: | ---: |
| India | 3.8375 | 3.8251 | 3.9828 | 3.9573 | 0.1585 |
| Italy | 1.1104 | 1.0690 | 1.2162 | 1.1748 | 0.1224 |

All errors are in g/dL against linked Hb. Patient MAE averages image errors within each accepted group first. The pooled image-head MAE changed from 2.4739 to 2.4471 (automatic minus manual, -0.0269). Mean absolute change in the predictions themselves was 0.1404. The original summary mislabelled the MAE change as an absolute shift. Rejected images contribute to coverage only. An empty stratum returns null.

| Reference Hb (g/dL) | Images | Groups | India manual / automatic MAE | Italy manual / automatic MAE |
| --- | ---: | ---: | ---: | ---: |
| Below 10 | 0 | 0 | No observations | No observations |
| 10 to below 12 | 14 | 8 | 3.0515 / 3.0952 | 0.5342 / 0.4991 |
| 12 or above | 23 | 16 | 4.3159 / 4.2695 | 1.4611 / 1.4158 |

Groups may span ranges across visits. These descriptive bands do not define diagnoses. Source and reference distributions, correlated images, ROI rejection and prior development selection limit interpretation. The difference between heads is much larger than the pooled ROI effect. Neither head has independent screening evidence. No clinical Hb response, binary accuracy, site selection policy or treatment advice follows from this analysis.

### Reproduce the historical comparison

Run from `ai-server` with authorized private inputs and a new output path. The command is intentionally specific to the original Phase 3C identities. It uses only the development bundle and checks both source tables. Keep all output private, including per-image rows.

```bash
python -m anemia_research.phase3c_roi_hb_pipeline "$E" "$V" "$OUT" \
  --checkpoint "$V/gpu-output/results/best.pt" \
  --checkpoint-sha256 8f2eca0af12acccb6836b795b90eeb10230f064fde98f1e1aa800e46b9e320c4 \
  --encoder-weights "$V/dataset/encoder.pth" --b4-weights "$E/b4.pth"
```

Keep the seven-image Peruvian test and separate 28-image Eyes-Defy-Anemia reserve sealed. The replay requires neither partition. Run synthetic regressions without setting `MEDISCAN_ANEMIA_EXPERIMENT_ROOT`.

```bash
python -m pytest -q tests/test_phase3c_pipeline.py tests/test_peru_gpu.py tests/test_anemia_conjunctiva.py tests/test_anemia_phase2.py tests/test_anemia_research.py tests/test_anemia_status.py
```
