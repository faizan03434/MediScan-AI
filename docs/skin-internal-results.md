# Internal five-class skin evaluation

1 January 2027. A fixed panel of three checkpoints was evaluated on the same 2,668 held-out images. MobileNetV3-Large was chosen on validation macro-F1 before the test. EfficientNet-B3 remains the proposal principal architecture. Neither the candidate nor the inference policy changed after handoff.

**Interpretation.** This is an internal image-level benchmark against dataset folder labels. Development metadata identified shared lesion IDs between training and validation, and a dimension-only control reached 85.16% validation accuracy. The test was not explored for shortcuts or linked to lesion IDs. These scores do not establish patient independence, external performance, phone accuracy or clinical safety. See the [protocol and development audit](skin-research.md).

## Fixed panel

| Model | Correct | Accuracy | Balanced accuracy | Macro precision | Macro recall | Macro F1 | Melanoma recall | Missed |
|---|---|---|---|---|---|---|---|---|
| MobileNetV3-Large | 2591 | 97.11% | 96.72% | 96.49% | 96.72% | 96.60% | 99.57% | 2 |
| ResNet-50 | 2590 | 97.08% | 96.56% | 96.30% | 96.56% | 96.43% | 100.00% | 0 |
| EfficientNet-B3 | 2576 | 96.55% | 95.17% | 95.84% | 95.17% | 95.43% | 99.78% | 1 |

Proposal point targets are 85% accuracy, 0.80 macro F1 and 0.85 melanoma recall. Models meeting all three on this partition are MobileNetV3-Large, ResNet-50, EfficientNet-B3. No decisions were made from these comparisons.

| Model | Accuracy 95% CI | Melanoma recall 95% CI | Mean max score | ECE10 | Brier | Macro AUC | Macro AP |
|---|---|---|---|---|---|---|---|
| MobileNetV3-Large | 96.41% to 97.68% | 98.44% to 99.88% | 90.07% | 0.07154 | 0.05193 | 0.99723 | 0.98645 |
| ResNet-50 | 96.37% to 97.65% | 99.18% to 100.00% | 90.01% | 0.07252 | 0.05284 | 0.99651 | 0.98518 |
| EfficientNet-B3 | 95.79% to 97.18% | 98.78% to 99.96% | 89.48% | 0.07482 | 0.06426 | 0.98485 | 0.96071 |

Wilson intervals assume independent Bernoulli images. Repeated lesions or patients can make them too narrow. No population-level inference or ranking significance is implied. Macro statistics average the five classes equally. Balanced accuracy equals macro recall. ROC-AUC and non-interpolated average precision are one-vs-rest, using unchanged scores. ECE10 averages absolute accuracy minus confidence gaps weighted by bin frequency over ten equal-width maximum-score bins (left inclusive, 1 in last bin). Multiclass Brier is the mean sum of five squared score errors per image, range 0 to 2. No calibration was fitted.

| Model | Parameters | Checkpoint MiB | Loop seconds | ms/image | SHA-256 of output checksums |
|---|---|---|---|---|---|
| MobileNetV3-Large | 2,976,757 | 34.48 | 253.56 | 95.04 | 9c9a37b343ff408fce776dc52690996d9fee6a58ad61d2e4d67907958946215c |
| ResNet-50 | 23,518,277 | 269.68 | 1146.58 | 429.75 | 9913017209001ad9dc779fa0aadc0b398f563a77b14e8517d70a81c080c4b3bb |
| EfficientNet-B3 | 10,703,917 | 123.38 | 687.42 | 257.65 | ce4bea8b5a2d51a7e49bdbfc7b85dfb072432716e480823a854d7bbc943e5b2a |

The checkpoint includes training state. CPU batch timing includes image I/O, decoding, transforms and inference, excluding startup, integrity preflight and report writing. There were 84 batches per model with a final batch of 12. Other tasks ran concurrently. These are elapsed throughput measurements, not a controlled speed ranking or the five-second single-scan benchmark.

## MobileNetV3-Large

| Class | Support | Precision | Recall | F1 | ROC-AUC | AP |
|---|---|---|---|---|---|---|
| Eczema | 227 | 100.00% | 99.56% | 99.78% | 1.000000 | 1.000000 |
| Melanoma | 462 | 99.57% | 99.57% | 99.57% | 0.999939 | 0.999741 |
| BCC | 489 | 95.45% | 98.77% | 97.09% | 0.998053 | 0.990529 |
| NV | 1186 | 98.38% | 97.22% | 97.79% | 0.997345 | 0.996781 |
| BKL | 304 | 89.07% | 88.49% | 88.78% | 0.990815 | 0.945181 |

| Actual / predicted | Eczema | Melanoma | BCC | NV | BKL |
|---|---|---|---|---|---|
| Eczema | 226 | 0 | 0 | 1 | 0 |
| Melanoma | 0 | 460 | 0 | 2 | 0 |
| BCC | 0 | 0 | 483 | 1 | 5 |
| NV | 0 | 2 | 3 | 1153 | 28 |
| BKL | 0 | 0 | 20 | 15 | 269 |

## ResNet-50

| Class | Support | Precision | Recall | F1 | ROC-AUC | AP |
|---|---|---|---|---|---|---|
| Eczema | 227 | 100.00% | 100.00% | 100.00% | 1.000000 | 1.000000 |
| Melanoma | 462 | 100.00% | 100.00% | 100.00% | 1.000000 | 1.000000 |
| BCC | 489 | 94.97% | 96.52% | 95.74% | 0.996072 | 0.988118 |
| NV | 1186 | 98.64% | 97.81% | 98.22% | 0.998078 | 0.998183 |
| BKL | 304 | 87.91% | 88.49% | 88.20% | 0.988414 | 0.939612 |

| Actual / predicted | Eczema | Melanoma | BCC | NV | BKL |
|---|---|---|---|---|---|
| Eczema | 227 | 0 | 0 | 0 | 0 |
| Melanoma | 0 | 462 | 0 | 0 | 0 |
| BCC | 0 | 0 | 472 | 1 | 16 |
| NV | 0 | 0 | 5 | 1160 | 21 |
| BKL | 0 | 0 | 20 | 15 | 269 |

## EfficientNet-B3

| Class | Support | Precision | Recall | F1 | ROC-AUC | AP |
|---|---|---|---|---|---|---|
| Eczema | 227 | 100.00% | 89.87% | 94.66% | 0.955898 | 0.958687 |
| Melanoma | 462 | 99.35% | 99.78% | 99.57% | 0.999968 | 0.999855 |
| BCC | 489 | 93.01% | 97.96% | 95.42% | 0.993010 | 0.908900 |
| NV | 1186 | 98.63% | 97.47% | 98.05% | 0.997683 | 0.994898 |
| BKL | 304 | 88.18% | 90.79% | 89.47% | 0.977679 | 0.941210 |

| Actual / predicted | Eczema | Melanoma | BCC | NV | BKL |
|---|---|---|---|---|---|
| Eczema | 204 | 1 | 16 | 4 | 2 |
| Melanoma | 0 | 461 | 0 | 0 | 1 |
| BCC | 0 | 0 | 479 | 2 | 8 |
| NV | 0 | 2 | 2 | 1156 | 26 |
| BKL | 0 | 0 | 18 | 10 | 276 |

## Reproducibility

Freeze SHA-256 e61d33d11b876a6c1223a55d2074a8c24b5908763bee41d19bdd55d05754c03b was recorded at 06:35:05 UTC before test access at 06:35:09 UTC. Expected CSV SHA-256 03856f8ec61b1fa784c5190c19d2304b4ac551b6235427319c36976558d9b40b came from the pre-existing split checksums, not a new handoff calculation. Each evaluation checked the CSV and all image hashes. The three output sets passed checksum, row-order, label, score and metric reconciliation.

Windows, Core i7-1355U, Python 3.11.9, PyTorch 2.4.1+cpu, torchvision 0.19.1+cpu, NumPy 1.26.4, Pillow 11.0.0 and scikit-learn 1.5.2. Seed 42, four intra-op threads, FP32 eval/no-grad, batch 32, zero loader workers, no shuffle, no augmentation and first softmax maximum. See [frozen identities](skin-research.md#locked-protocol-v1---no-test-access-during-preparation).

The private archive holds the original evaluator, imported package, configuration digests, preflight records and per-model results. The [reporting script](../ai-server/scripts/report_skin_predictions.py) takes one preserved predictions.csv and prints aggregate JSON without performing inference. The frozen reporting copy has SHA-256 16d2241cb7a8ec6a974ec79e1b32ecda57de9dece8f432dc0935d1ffd4362069. The repository version adds a final newline. The [evaluator](../ai-server/scripts/evaluate_five_class_locked_test.py) is retained for audit. Do not rerun the completed panel for development or tuning.
