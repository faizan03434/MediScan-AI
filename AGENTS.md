# MediScan AI

- Expo lives in apps/mobile. The .NET 9 gateway in backend/MediScan.API calls the internal FastAPI app in ai-server. Keep clinical scan release decisions in ClinicalScanPolicy. Research scores must stay out of patient results, advice and history.
- Inspect Git status, staged and unstaged diffs and untracked files before editing. Preserve unrelated work, including linked worktrees. Stage only reviewed paths.
- From ai-server with the project Python 3.11 environment active, run python -m pytest -q tests/test_five_class_skin.py tests/test_image_upload_security.py tests/test_preview.py tests/test_skin_inference.py tests/test_skin_reliability.py tests/test_runtime_settings.py tests/test_model_readiness.py tests/test_skin_evidence.py.
- From the repository root after restore, run dotnet test backend/MediScan.Tests --no-restore --filter FullyQualifiedName~FiveClassSkin. See [skin protocol](docs/skin-research.md) for real-host checks and proposal alignment.
- Keep datasets, private manifests, experiment outputs, weights, credentials and personal paths outside Git. Load only pinned artifacts with the strict weights-only loader.
- The [five-class internal test](docs/skin-internal-results.md) has already run. Use archived predictions for reporting. Keep test images and manifests out of development, selection and calibration. Changed models need an untouched evaluation cohort. Use synthetic uploads for integration tests.
- For evaluator regression tests run python -m unittest discover -s tests -p test_evaluate_five_class_locked_test.py from ai-server. This uses synthetic fixtures only.
