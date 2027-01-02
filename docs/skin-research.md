# Five-class skin research demo and evaluation protocol

The [internal test report](skin-internal-results.md) records the completed panel. All three models ran once. Preserve the original outputs for reporting. The partition has now been used and cannot serve as a fresh evaluation for changed models.

This implementation supports private Development model tests. Clinical inference stays disabled. The ordinary Expo /scan submission, storage, history and recommendations do not use this route. The detector, confidence policy, patient-consent workflow and ONNX export described on proposal pages 7-12 are outside this demonstration.

## Reproduce locally

Use Python 3.11 with ai-server/requirements.txt and the .NET 9 runtime. From the repository root after restore, run the following in PowerShell. The tests create disposable SQLite accounts and use actual Kestrel and Uvicorn on loopback. MEDISCAN_AI_PYTHON can select the interpreter instead of the ai-server virtual environment.

~~~powershell
dotnet test backend/MediScan.Tests -c Release --no-restore --filter FullyQualifiedName~FiveClassSkin
~~~

Leave MEDISCAN_DEMO_CHECKPOINT unset to check a missing model. Set it to the absolute private MobileNet checkpoint filename and repeat with --logger "console;verbosity=detailed" to check readiness, digest, multipart predictions, audit and latency. The test generates its own keys. A 1x1 PNG exercises plumbing only. On a Core i7-1355U, Windows, .NET 9.0.20 and torch 2.4.1 CPU with OMP_NUM_THREADS=4, a Debug loopback run took 3278, 287, 207 and 172 ms after service startup. Other workload was concurrent. The final Release run took 1130, 260, 242 and 379 ms. Stopping the AI process produced a redacted gateway 503. Report startup separately from request time. Include decode, transfer and queueing on realistic synthetic sizes before claiming the five-second CPU target.

For manual operation, bind both services to loopback. Set Research__FiveClassDemo=true only on a private Development API, with a protected Admin account. Never expose a seeded development instance. Match AiServer__Url to the AI origin and AiServer__ApiKey to AI_API_KEY (generated secret, at least 32 characters, no internal-dev). Configure AI_FIVE_CLASS_SKIN_CHECKPOINT_PATH on FastAPI. Check authenticated /health for skin_five_class_research.ready and checkpoint_sha256. Overall readiness belongs to the separate triage model.

Compose already maps ./ai-server/models to /app/models. The optional [override](../docker-compose.skin-demo.yml) mounts a private host file separately at /app/demo.pth, read-only with source creation disabled. Start only the loopback AI service. The Compose gateway stays disabled for research. From the repository root with MEDISCAN_DEMO_CHECKPOINT set to an absolute host filename and AI_SERVER_API_KEY supplied securely, run

~~~powershell
$compose = @("-f", "docker-compose.yml", "-f", "docker-compose.skin-demo.yml")
docker compose @compose config --quiet
docker compose @compose up -d --build --no-deps ai-server
docker compose @compose exec -T ai-server python -c "import hashlib, pathlib, os, json, urllib.request as u; p=pathlib.Path('/app/demo.pth'); h=hashlib.sha256(p.read_bytes()).hexdigest(); assert h=='7af984d23d4313eadc7f2527d606585123f7ff4f4ee6563e6e74c3e6de3c47c4'; req=u.Request('http://127.0.0.1:8000/health',headers={'Authorization':'Bearer '+os.environ['AI_API_KEY']}); s=json.load(u.urlopen(req,timeout=10))['skin_five_class_research']; assert s['ready'] and s['checkpoint_sha256']==h; print('verified')"
~~~

Wait for service startup before running the last command. Never print rendered Compose configuration containing secrets. For a local gateway use the loopback AI port and the same generated key.

POST /api/v1/research/skin/five-class with a gateway JWT, X-Research-Input set to synthetic and one multipart image field named image. The declaration relies on the operator. It cannot establish consent. Synthetic is the default. See [Development model tests](MANUAL_VERIFICATION.md#development-model-tests) for the separate authorized-image switches and declaration. The gateway records SyntheticSkinDemoRequested with the actor before forwarding, without persisting an image or result in scan history. Framework multipart buffers may temporarily spool to disk. The AI service trusts the internal bearer credential and must remain private.

The internal request needs Content-Length. Maximum file size is 10 MiB, envelope 11 MiB. Still JPEG, PNG and WebP only, at most 20 MP, 10,000 pixels per side and 10:1 aspect ratio to bound short-edge resizing. Two concurrent requests per AI worker. A gateway cancellation or 45-second deadline cannot interrupt an already running PyTorch kernel. The response contains five uncalibrated softmax scores with mandatory human review. No diagnosis, urgency, advice, YOLO crop or 0.60 rule is applied.

## Development evidence

Proposal pp. 7-9 and 13 describe about 2,000 images with a placeholder reference [10]. Run configs instead identify ismailpromus/skin-diseases-image-dataset. Permission and redistribution rights remain unresolved. Keep data, labels, private reports and weights local. The offline sample package alone cannot establish the proposed 5% label check.

Audit and split summaries report 27,153 images, 8,964 outside selected folders, 268 quarantined (47 exact and 221 perceptual), 131 additional exact copies excluded, leaving 17,790. Eczema excludes the separate atopic dermatitis folder. Class totals in checkpoint order are 1,514 / 3,082 / 3,262 / 7,905 / 2,027. Seed 42 stratification by image gave 12,454 train and 2,668 validation. The split summary lists 2,668 sealed. No shared train/validation SHA-256 values. The audit used identical dHash groups (distance zero), which cannot exclude near duplicates. Patient independence is unknown. The development linkage below found shared lesions.

Run the following with the project environment active. Supply the directory containing train.csv and validation.csv, the parent of IMG_CLASSES, and the pinned checkpoint. The script checks development CSV digests and validation image bytes and prints aggregates only.

~~~powershell
python ai-server/scripts/verify_skin_validation.py $env:SKIN_SPLITS $env:SKIN_ROOT $env:MEDISCAN_DEMO_CHECKPOINT
~~~

A majority label lookup learned on training width and height alone, falling back to NV for unseen sizes, gets 2,272/2,668 correct (85.16%), including all 462 melanomas and zero BKL. Every development lesion filename contains ISIC and no eczema filename does. Original dimensions and names are not model features, but source, compression and acquisition cues may survive preprocessing. This is strong confounding evidence. ISIC names alone do not identify HAM10000 membership.

### Development-only source and attribution audit

Run from the repository root in the AI environment. SKIN_ROOT is the parent of IMG_CLASSES. CAM_OUTPUT must be a fresh private directory. Omit the --gradcam group to run only the metadata checks.

~~~powershell
python ai-server/scripts/audit_skin_sources.py $env:SKIN_SPLITS $env:HAM_METADATA --gradcam $env:SKIN_ROOT $env:MEDISCAN_DEMO_CHECKPOINT $env:CAM_OUTPUT
~~~

The local 10,015-row HAM10000 metadata CSV had SHA-256 06aee5e603d313ba69de38263053c792a1dff030eb9c44a96ceb477ceefb99a5. Joining exact filename stems to image_id yielded 5,176 training matches (4,519 lesions) and 1,124 validation matches (1,086 lesions), with zero mapped diagnosis conflicts. No matched image IDs were shared across splits, but **236 lesion IDs were shared**. In validation, 245 rows had a lesion ID also seen in training (150 NV, 58 BKL, 37 BCC). No melanoma or eczema stems matched. These are metadata links, without byte-level HAM confirmation. Do not infer that unmatched images are independent or extrapolate these counts to the held-out split. The full HAM collection is unsuitable as an independent comparator.

MobileNet Grad-CAM used the first three validation images by ascending SHA-256 per class, after checking image bytes. The target was the predicted logit. The method spatially averaged gradients over the final features block, summed weighted activations, applied ReLU and bilinearly upsampled to 300x300. All 15 maps had positive mass. The outer 30-pixel frame covers 36% of the crop and held a median 26.32% of attribution, with over half the mass there in 3/15 cases. This small descriptive check cannot establish lesion localization, rule out shortcuts or establish causal dependence. Private maps are retained separately.

All three configs use ImageNet-1K V1, dropout 0.3 then a five-output linear head, AdamW (5e-5 max LR, 0.01 decay), OneCycleLR, batch 32, smoothed cross entropy 0.1, up to 60 epochs, patience 10 on validation macro-F1. No weighted sampling or NV cap. EXIF transpose, RGB, bicubic short side 320, center crop 300, tensor and ImageNet normalization. Training adds +/-7 degree bilinear rotation with black fill before crop, horizontal flip 0.5 and brightness/contrast/saturation 0.1, hue 0.02. These approximate small pose and colour changes. Inspect corner artifacts and colour-sensitive errors. The proposal's +/-15 degree rotation, random erasing, separate blur and lighting simulations were not used. Validate such changes on development data before adopting them.

| Model | Best / completed | Accuracy | Macro P / R / F1 (%) | Melanoma recall | Train / validation loss at best |
|---|---|---|---|---|---|
| MobileNetV3-Large | 41 / 51 | 96.8141% | 96.3404 / 96.2974 / 96.3171 | 460/462 | 0.4002 / 0.4686 |
| ResNet-50 | 59 / 60 | 96.8141% | 96.1492 / 96.2011 / 96.1749 | 461/462 | 0.3922 / 0.4618 |
| EfficientNet-B3 | 39 / 49 | 96.4018% | 95.9490 / 94.8835 / 95.3645 | 461/462 | 0.3983 / 0.7495 |

All three best epochs and aggregate scores reconcile with the epoch and per-class CSVs. MobileNet v2 training returned zero, followed by a weights-only verification error and terminal Kaggle ERROR. The local verification record reports 2,758 checks. The delivery CPU replay independently recovered MobileNet scores. ResNet was checked from aggregates. B3 saved validation predictions match the validation labels and counts. Seven wrong eczema predictions had confidence at least 0.99 and some stored true scores are zero. Extreme logits can increase cross entropy sharply despite similar accuracy. The preserved CPU loss 0.749390 versus logged 0.749453 is a separate small numerical difference. Augmentation, dropout and changing weights also make training loss different from evaluation loss.

MobileNet validation confusion matrix, rows true and columns predicted in Eczema, Melanoma, BCC, NV, BKL order

~~~
227   0   0    0   0
  0 460   1    1   0
  0   0 466   11  12
  0   5   4 1160  17
  0   1  21   12 270
~~~

One-vs-rest AUC in order was 1.00000, 0.99751, 0.99498, 0.99497, 0.98324. Mean maximum score was 0.9019, ten equal-width bin top-label ECE 0.0689, with 18 errors scoring at least 0.90. BKL had the lowest recall (270/304). These are selected internal validation estimates. Neither the small lead over ResNet nor generalization to new patients is established.

## Locked protocol v1 - no test access during preparation

This is the pre-execution plan. The evaluator and imported package were archived from the research checkout before handoff. The initial PowerShell fixture wrapper stopped on a pytest plugin warning. The second fixture run lacked the validation helper and failed two checks. After including it, all 25 synthetic tests passed. The environment, reporting code and checkpoint hashes were frozen before opening the test CSV. No held-out run was interrupted or repeated.

Freeze MobileNet as the demonstration candidate by validation macro-F1. Preserve B3 as the proposal principal comparison and ResNet as the other baseline. Report all three once as a fixed panel without changing selection. Pin best checkpoint SHA-256 values

- mobilenet_v3_large - 7af984d23d4313eadc7f2527d606585123f7ff4f4ee6563e6e74c3e6de3c47c4
- efficientnet_b3 - 092aa91ff401d634e14547298f93d268f5bd8c0e2cd316de1e0ce34a0dfe9d15
- resnet50 - f2344fd0a84c79a82e83f9a8a25e232ae571093fddb6860a64079321023df61c

1. Before execution, preserve the research checkout evaluator (ai-server/scripts/evaluate_five_class_locked_test.py, SHA-256 c4ee489657918d8dec02e3707faa04e8d476ab57c9a900b05d5b16d2f63f7d0d), imported package and environment privately. Use the existing seed-42 split checksum record for the expected test digest. Never derive the expected value from the file being checked. Exercise reporting on validation fixtures first.
2. Only during the requested locked run, use a fresh private output directory per model. Require matching manifest, image and checkpoint hashes and 2,668 rows. Stop on integrity failure. CPU FP32, batch 32, zero workers, unchanged validation preprocessing, no augmentation, first argmax, no thresholds or calibration. Retain the predictions and hashes to compute reports without rerunning inference.
3. Report accuracy (target 85%), macro precision, recall and F1 (F1 target 0.80), per-class metrics, melanoma recall (target 0.85), confusion matrices and one-vs-rest AUC using saved scores. Give descriptive 95% Wilson intervals for accuracy and melanoma recall with image independence caveat. Use validation examples for Grad-CAM and source investigations. Time cold and repeated warm calls separately. No post-test tuning.
4. Label this an internal image-level test only. Independently establish source and lesion IDs before claiming per-source or external performance. For HAM10000 restrict to MEL/BCC/NV/BKL, exclude AKIEC and other classes, check IDs, hashes and perceptual matches across datasets, separate fine-tuning from evaluation by lesion and patient where available. If overlap cannot be excluded, do not call it external. A new training or cropping protocol needs its own untouched evaluation cohort.
