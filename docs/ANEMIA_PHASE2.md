# Anaemia Phase 2 - development-only evidence

**Decision.** Keep the eight-feature colour model as a research comparator. Its error changes substantially with the site, capture conditions and Hb distribution. These results do not support phone inference, diagnosis or an abstention threshold. The [first iteration](ANEMIA_RESEARCH.md) describes the original frozen image split.

## Why the cohort changed

The [Eyes-Defy-Anemia publication](https://www.sciencedirect.com/science/article/pii/S0933365722002299) and packaged acquisition notes describe provider-segmented regions, blood measurements and controlled lighting. Number joins a site workbook to a folder. Use the whole site/Number record as one unit across photographs and segment variants. Neither acquisition timing nor independent subject identity was authenticated. Six Italian folders lack exposed forniceal tissue. They still have palpebral images. All 218 folders list one original JPG and at least one palpebral file. The archive has one alternative segment pair in India.

This audit used the 158 development rows and 32 previously excluded rows. Archive-wide checks were limited to existing inventory, workbook identity and numeric record keys. Only allowlisted measurements were resolved. No reserve manifest, reserve pixels or reserve outcomes were used. Holdout overlap with new records is untested.

Of the exclusions, 29 palpebral segments have opaque alpha, one has minimum alpha 191 and one is RGB. All 31 encode the existing region against white. Validate PNG structure and CRC, permit only ancillary iCCP damage, remove only border-connected exact white, preserve enclosed highlights and verify the supplied pixels against the corresponding EXIF-oriented photograph. Require area fraction between 0.005 and 0.5, at least 99% in one component, aspect difference at most 0.01, mean channel disagreement at most 12/255 inside and at least 30/255 outside. These are intake checks based on this encoding, not validated mobile quality criteria. Foreground disagreement ranged from 0.03 to 6.38 channel units. None of the 32 had a bad profile or critical corruption. The last record lacks Hb and stays excluded.

Keep all 31 additions unassigned. Development plus recovered contains 189 unique crop pixel arrays in 180 connected components. Nine radius-four DCT hash pairs include one new link to training with discordant Hb. Flag this pair for review. Never treat perceptual similarity as proven identity. Existing training and validation have no crossing links. The original 28-image reserve remains outside this manifest.

| Source | Records | Mean Hb | Median | Below 10 | Below 13 |
| --- | ---: | ---: | ---: | ---: | ---: |
| India development | 81 | 11.50 | 11.3 | 20 | 61 |
| Italy development | 77 | 14.66 | 15.0 | 1 | 5 |
| Italy recovered | 31 | 11.50 | 11.4 | 8 | 24 |

The original alpha requirement preferentially removed lower-Hb records. Collection site, mask format and selection are confounded. The bands are descriptive only. Do not assign the observed transfer failure solely to geography or lighting.

## Development transfer

For each direction keep the source's original training rows for fitting and its validation rows for early stopping. Predict all opposite-site development rows exactly once per fitted head. No target-site means, preprocessing statistics, normalization, feature selection or stopping feedback. The fixed ImageNet encoder runs in evaluation mode. Cached horizontal flips are training-only. The original mixed models were replayed exactly on mixed validation. The only new method is ridge on the three mean RGB fractions, a test of overall brightness invariance. It uses source training standardization, unpenalized intercept and fixed lambda equal to training count in the sum-of-squares objective.

Errors in g/dL, each entry MAE / RMSE / signed mean prediction minus reference.

| Method | India to Italy (67 fit, 14 stop, 77 score) | Italy to India (63 fit, 14 stop, 81 score) | Mixed (130 fit, 28 validation) |
| --- | --- | --- | --- |
| Training mean | 3.119 / 3.316 / -2.998 | 3.284 / 3.775 / +3.146 | 2.244 / 2.613 / +0.385 |
| Site mean | unavailable | unavailable | 1.445 / 1.765 / +0.431 |
| Colour | 1.500 / 1.870 / -1.248 | 2.575 / 2.987 / +2.412 | 1.396 / 1.668 / +0.327 |
| RGB fractions ridge | 2.297 / 2.567 / -2.181 | 3.153 / 3.595 / +3.047 | 1.700 / 1.979 / +0.238 |
| Frozen MobileNetV3-Small | 2.767 / 3.010 / -2.640 | 3.289 / 3.791 / +3.150 | 1.687 / 2.128 / +0.428 |
| Frozen EfficientNet-B4 | 2.896 / 3.110 / -2.770 | 3.458 / 3.922 / +3.302 | 1.707 / 2.137 / +0.209 |

The descriptive 95% intervals for colour MAE are 1.241-1.770 and 2.250-2.893 respectively. Resample 74 and 76 target components 10,000 times with replacement, seed 42. This assumes independent groups and fixed models, ignoring training and selection variation. Mixed validation informed earlier selection. This is neither a prospective study nor an external patient-independent evaluation.

For India to Italy the fit range is 8.0-17.1 versus target 7.0-17.4. Two targets fall outside. For Italy to India the fit range is 7.0-17.4 versus target 7.6-17.1. The Italy-trained colour head overestimates the 20 Indian values below 10 by 4.49 on average. Range endpoints conceal this support gap. Mixed validation MAE is 1.812 in India and 0.980 in Italy (14 each). Attenuating red alone by 5% changes mixed colour estimates by 0.80 on average. Reducing all encoded channels by 10% changes them by 0.81. These are deterministic float-gain simulations, without clipping or rounding. They do not measure actual camera robustness.

## Reproduction

Run from ai-server in the Phase 1 environment. E is the private experiment root. V is a fresh private directory. Provide the CRC-checked JPGs of only the previous exclusions at V/sources/dataset anemia/Italy/<Number>/ using their original names. Preserve the source ZIP directory, checked spreadsheets and segment paths. The adapters deliberately pin this intake. Do not run the original all-image preparation on the sealed cohort.

```bash
PIN=bacd923228e59943d197fe5c5e8e3e49f8776ce486c516adc9ced0c8bbf75932
python -m anemia_research.dev_features "$E/cohort2" "$E/split2" "$E" "$V/features" --pin "$PIN"
# Record the printed index identity as CACHE for this run.
python -m anemia_research.recovery "$E" "$V/sources" "$V/recovery1" --pin "$PIN"
python -m anemia_research.cross_site "$E/cohort2" "$E/split2" "$V/features" "$E" "$V/transfer1" --pin "$PIN" --cache-pin "$CACHE"
python -m anemia_research.diagnostics "$E" "$V" "$V/diagnostics1" --pin "$PIN" --cache-pin "$CACHE"
python -m pytest -q tests/test_anemia_phase2.py tests/test_anemia_research.py tests/test_anemia_status.py tests/test_preview.py
```

Transfer directories are named by **fitting** site. Each head has a sidecar with architecture, protocol identity, epoch and SHA-256. Keep plan.json, hashes.json, metrics.json, predictions, recovered audit, grouped manifest and diagnostics private. Restore with the pinned head loader and matching preprocessing only.

## Additional cohorts

The [Indian Eye Conjunctiva Dataset](https://india-data.org/dataset-details/e7e70f8c-60b8-454a-816a-ec471ebad73c) is private. Its listing reports 348 individuals, 656 records, Hb and boxes. Use Request Access and the displayed Data User Agreement. Check overlap with prior Indian records before considering pooling.

[Valles et al., Peruvian cohort v1](https://data.mendeley.com/datasets/pvzy2yvk8s/1), CC BY 4.0, reports original pregnancy data. The ZIP directory, CSV joins and COCO records support 195 patient IDs, 404 visits, 432 images and 202 annotated images from 121 IDs. 102 patients have multiple visits. Two byte-identical images from one patient have conflicting visit Hb. Both hashes were checked against the archive. Quarantine both before Hb analysis and check the remaining images and consent scope. Keep all visits together. No Peruvian records were used for training or evaluation. This population requires separate reporting.

Next evaluate segmentation by patient, compare predicted versus manual ROI effects on downstream Hb error, and validate capture rejection before enabling restricted inference. Continue safe abstention in the application.
