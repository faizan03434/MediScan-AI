"""Synthetic-only tests for safe five-class checkpoint loading and locked-test evaluation.

No real test.csv, dataset images, or experiment checkpoints are accessed.
"""
from __future__ import annotations

import codecs
import contextlib
import copy
import csv
import hashlib
import importlib.util
import io
import json
import math
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import torch
from PIL import Image

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))
SCRIPTS_DIR = SERVER_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from proposal_five_class import config as cfg  # noqa: E402
import proposal_five_class.data as data_module  # noqa: E402
from proposal_five_class.checkpoint import load_checkpoint  # noqa: E402
from proposal_five_class.errors import CheckpointError  # noqa: E402
from proposal_five_class.metrics import compute_classification_metrics  # noqa: E402
from proposal_five_class.model import (  # noqa: E402
    PretrainedWeightsSpec,
    build_model,
    describe_model,
)
from proposal_five_class.safe_checkpoint import (  # noqa: E402
    SAFE_LOAD_DESCRIPTION,
    build_numpy_safe_globals,
    load_five_class_model_from_checkpoint,
    safe_load_checkpoint_payload,
    safe_torch_load,
    validate_checkpoint_basic_payload,
    validate_five_class_checkpoint_metadata,
    validate_five_class_checkpoint_state_dict,
)
import evaluate_five_class_locked_test as evaluator  # noqa: E402

_PAYLOAD_CACHE: dict[str, dict] = {}


def _sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _synthetic_checkpoint_payload(architecture: str) -> dict:
    if architecture not in _PAYLOAD_CACHE:
        torch.manual_seed(123)
        weights_spec = PretrainedWeightsSpec(
            selection="none",
            identifier="SYNTHETIC_TEST_ONLY",
            url=None,
        )
        model = build_model(
            architecture,
            weights_spec,
            num_classes=cfg.NUM_CLASSES,
            dropout=cfg.DROPOUT,
            allow_untrained=True,
        )
        spec = cfg.get_architecture_spec(architecture)
        state_dict = {
            key: value.detach().cpu().clone()
            for key, value in model.state_dict().items()
        }
        payload = {
            "format_version": "1.0",
            "architecture": spec.architecture_name,
            "num_classes": cfg.NUM_CLASSES,
            "class_names": list(cfg.CLASS_NAMES),
            "epoch": 3,
            "best_epoch": 2,
            "best_val_macro_f1": 0.5,
            "label_status": cfg.DEFAULT_LABEL_STATUS,
            "model_state_dict": state_dict,
            "config": {
                "class_order": list(cfg.CLASS_NAMES),
                "class_to_index": dict(cfg.CLASS_TO_INDEX),
                "label_status": cfg.DEFAULT_LABEL_STATUS,
                "model": describe_model(
                    weights_spec,
                    architecture=architecture,
                    num_classes=cfg.NUM_CLASSES,
                    dropout=cfg.DROPOUT,
                ),
            },
        }
        _PAYLOAD_CACHE[architecture] = payload
    return copy.deepcopy(_PAYLOAD_CACHE[architecture])


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    columns = [
        "relative_path",
        "proposed_class",
        "partition",
        "sha256",
        "label_status",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="raise")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _make_synthetic_fixture(root: Path) -> dict:
    data_root = root / "images_root"
    data_root.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, str]] = []
    for index, name in enumerate(cfg.CLASS_NAMES):
        relative_path = f"class_{index}/{name}_{index}.png"
        image_path = data_root / relative_path
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image = Image.new(
            "RGB",
            (24, 24),
            color=((index * 41) % 256, (index * 67) % 256, (index * 97) % 256),
        )
        image.save(image_path)
        rows.append(
            {
                "relative_path": relative_path,
                "proposed_class": name,
                "partition": "test",
                "sha256": _sha256_bytes(image_path),
                "label_status": cfg.DEFAULT_LABEL_STATUS,
            }
        )
    test_csv = root / "test.csv"
    _write_csv(test_csv, rows)
    return {
        "root": root,
        "data_root": data_root,
        "test_csv": test_csv,
        "rows": rows,
    }


def _write_payload(path: Path, payload: dict) -> str:
    torch.save(payload, path)
    return _sha256_bytes(path)


def _write_text_checkpoint(path: Path, text: str) -> str:
    path.write_text(text, encoding="utf-8")
    return _sha256_bytes(path)


def _valid_argv(
    *,
    architecture: str,
    checkpoint: Path,
    checkpoint_sha256: str,
    test_csv: Path,
    test_csv_sha256: str,
    data_root: Path,
    output_dir: Path,
    batch_size: int = 5,
) -> list[str]:
    return [
        "--architecture",
        architecture,
        "--checkpoint",
        str(checkpoint),
        "--expected-checkpoint-sha256",
        checkpoint_sha256,
        "--test-csv",
        str(test_csv),
        "--expected-test-csv-sha256",
        test_csv_sha256,
        "--data-root",
        str(data_root),
        "--output-dir",
        str(output_dir),
        "--batch-size",
        str(batch_size),
        "--num-workers",
        "0",
    ]


def _run_main(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = evaluator.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class _SentinelSafeGlobal:
    pass


class _MaliciousPayload:
    def __init__(self, marker_path: Path) -> None:
        self.marker_path = marker_path

    def __reduce__(self):
        command = (
            f'"{sys.executable}" -c "from pathlib import Path; '
            f"Path(r'{self.marker_path}').write_text('pwned')\""
        )
        return (os.system, (command,))


class SafeCheckpointLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="mediscan_safe_ckpt_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(self._clear_safe_globals)
        self._clear_safe_globals()

    @staticmethod
    def _clear_safe_globals() -> None:
        torch.serialization.clear_safe_globals()

    def test_01_numpy_safe_globals_include_actual_and_compat_alias_qualname(self) -> None:
        safe_globals = build_numpy_safe_globals()
        self.assertIn(np.ndarray, safe_globals)
        self.assertIn(np.dtype, safe_globals)
        for function_name, module_path in (
            ("_reconstruct", "numpy._core.multiarray"),
            ("_reconstruct", "numpy.core.multiarray"),
            ("scalar", "numpy._core.multiarray"),
            ("scalar", "numpy.core.multiarray"),
        ):
            matches = [
                item
                for item in safe_globals
                if getattr(item, "__module__", None) == module_path
                and getattr(item, "__name__", None) == function_name
                and getattr(item, "__qualname__", None) == function_name
            ]
            self.assertTrue(matches, f"missing safe global {module_path}.{function_name}")
        registered_paths = {
            f"{item.__module__}.{item.__name__}" for item in safe_globals
        }
        self.assertIn("numpy._core.multiarray._reconstruct", registered_paths)
        self.assertIn("numpy.core.multiarray._reconstruct", registered_paths)
        self.assertIn("numpy._core.multiarray.scalar", registered_paths)
        self.assertIn("numpy.core.multiarray.scalar", registered_paths)
        self.assertIn(codecs.encode, safe_globals)

    def test_02_safe_torch_load_loads_numpy_state_clears_and_restores_globals(self) -> None:
        payload_path = self.root / "numpy_state.pth"
        np.random.seed(7)
        expected_state = np.random.get_state()
        torch.save(
            {
                "tensor": torch.arange(4, dtype=torch.float32),
                "numpy_state": expected_state,
                "array": np.arange(6, dtype=np.uint32),
            },
            payload_path,
        )
        self.assertEqual(torch.serialization.get_safe_globals(), [])
        loaded = safe_torch_load(payload_path, map_location="cpu")
        self.assertEqual(torch.serialization.get_safe_globals(), [])
        self.assertTrue(torch.equal(loaded["tensor"], torch.arange(4, dtype=torch.float32)))
        self.assertEqual(loaded["numpy_state"][0], expected_state[0])
        np.testing.assert_array_equal(loaded["numpy_state"][1], expected_state[1])
        np.testing.assert_array_equal(loaded["array"], np.arange(6, dtype=np.uint32))

        torch.serialization.add_safe_globals([_SentinelSafeGlobal])
        try:
            loaded_again = safe_load_checkpoint_payload(payload_path, map_location="cpu")
            self.assertTrue(torch.equal(loaded_again["tensor"], loaded["tensor"]))
            self.assertIn(
                _SentinelSafeGlobal, torch.serialization.get_safe_globals()
            )
        finally:
            torch.serialization.clear_safe_globals()

    def test_03_unsupported_and_malicious_payloads_fail_closed_without_execution(self) -> None:
        marker = self.root / "should_never_exist.txt"
        malicious_path = self.root / "malicious.pth"
        torch.save(_MaliciousPayload(marker), malicious_path)
        self.assertFalse(marker.exists())
        with self.assertRaises(CheckpointError) as caught:
            safe_load_checkpoint_payload(malicious_path)
        self.assertIn("weights_only=True", str(caught.exception))
        self.assertFalse(marker.exists())
        self.assertEqual(torch.serialization.get_safe_globals(), [])

        non_dict_path = self.root / "list_payload.pth"
        torch.save([1, 2, 3], non_dict_path)
        with self.assertRaises(CheckpointError):
            safe_load_checkpoint_payload(non_dict_path)

        unsupported_path = self.root / "unsupported.pth"
        torch.save({"x": Path("some/path")}, unsupported_path)
        with self.assertRaises(CheckpointError):
            safe_load_checkpoint_payload(unsupported_path)
        self.assertEqual(torch.serialization.get_safe_globals(), [])

    def test_04_safe_sources_have_no_unsafe_full_pickle_literal(self) -> None:
        import proposal_five_class.checkpoint as checkpoint_module
        import proposal_five_class.safe_checkpoint as safe_checkpoint_module

        for module in (checkpoint_module, safe_checkpoint_module):
            source = Path(module.__file__).read_text(encoding="utf-8")
            self.assertNotIn("weights_only=False", source)
        reproduce_source = (
            SCRIPTS_DIR / "reproduce_five_class_validation.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("weights_only=False", reproduce_source)
        evaluator_source = (
            SCRIPTS_DIR / "evaluate_five_class_locked_test.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("weights_only=False", evaluator_source)
        self.assertNotIn("torch.load(", evaluator_source)
        self.assertNotIn("load_split_csv(", evaluator_source)

    def test_05_training_load_checkpoint_is_safe_and_validates_basics(self) -> None:
        payload = _synthetic_checkpoint_payload("mobilenet_v3_large")
        payload["rng_state"] = {"numpy": np.random.get_state()}
        valid_path = self.root / "valid.pth"
        torch.save(payload, valid_path)
        loaded = load_checkpoint(valid_path, map_location="cpu")
        self.assertEqual(loaded["architecture"], cfg.get_architecture_spec("mobilenet_v3_large").architecture_name)
        self.assertEqual(torch.serialization.get_safe_globals(), [])

        bad_path = self.root / "bad_state.pth"
        bad = copy.deepcopy(payload)
        first_tensor_key = next(
            key
            for key, value in bad["model_state_dict"].items()
            if value.is_floating_point()
        )
        bad["model_state_dict"][first_tensor_key] = torch.full(
            tuple(bad["model_state_dict"][first_tensor_key].shape), float("nan")
        )
        torch.save(bad, bad_path)
        with self.assertRaises(CheckpointError) as caught:
            load_checkpoint(bad_path, map_location="cpu")
        self.assertIn("Non-finite", str(caught.exception))

        bad_class_path = self.root / "bad_class.pth"
        bad_class = copy.deepcopy(payload)
        bad_class["class_names"] = list(reversed(cfg.CLASS_NAMES))
        torch.save(bad_class, bad_class_path)
        with self.assertRaises(CheckpointError) as caught:
            load_checkpoint(bad_class_path, map_location="cpu")
        self.assertIn("class_names", str(caught.exception))

        bad_arch_path = self.root / "bad_arch.pth"
        bad_arch = copy.deepcopy(payload)
        bad_arch["architecture"] = "vgg16"
        torch.save(bad_arch, bad_arch_path)
        with self.assertRaises(CheckpointError) as caught:
            load_checkpoint(bad_arch_path, map_location="cpu")
        self.assertIn("architecture", str(caught.exception))

        corrupt_path = self.root / "corrupt.pth"
        corrupt_path.write_bytes(b"not a checkpoint")
        with self.assertRaises(CheckpointError) as caught:
            load_checkpoint(corrupt_path, map_location="cpu")
        self.assertIn("Failed to load resume checkpoint", str(caught.exception))
        with self.assertRaises(CheckpointError) as caught:
            load_checkpoint(self.root / "missing.pth", map_location="cpu")
        self.assertIn("Resume checkpoint not found", str(caught.exception))

    def test_05b_malformed_unhashable_architecture_fails_as_checkpoint_error(self) -> None:
        payload = _synthetic_checkpoint_payload("mobilenet_v3_large")
        mutated = copy.deepcopy(payload)
        mutated["architecture"] = []
        with self.assertRaises(CheckpointError):
            validate_checkpoint_basic_payload(mutated)
        with self.assertRaises(CheckpointError):
            validate_five_class_checkpoint_metadata(
                mutated, architecture="mobilenet_v3_large"
            )
        mutated_config_arch = copy.deepcopy(payload)
        mutated_config_arch["config"]["model"]["architecture"] = []
        with self.assertRaises(CheckpointError):
            validate_five_class_checkpoint_metadata(
                mutated_config_arch, architecture="mobilenet_v3_large"
            )
        bad_path = self.root / "unhashable_architecture.pth"
        torch.save(mutated, bad_path)
        with self.assertRaises(CheckpointError) as caught:
            load_checkpoint(bad_path, map_location="cpu")
        self.assertIn("architecture", str(caught.exception))

    def test_06_reproduce_script_safe_loader_uses_shared_registration(self) -> None:
        script_path = SCRIPTS_DIR / "reproduce_five_class_validation.py"
        spec = importlib.util.spec_from_file_location(
            "reproduce_five_class_validation_test_module", script_path
        )
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)

        payload_path = self.root / "reproduce_payload.pth"
        torch.save(
            {
                "tensor": torch.ones(2),
                "numpy_state": np.random.get_state(),
            },
            payload_path,
        )
        loaded = module.safe_load_checkpoint(payload_path)
        self.assertTrue(torch.equal(loaded["tensor"], torch.ones(2)))
        self.assertEqual(torch.serialization.get_safe_globals(), [])

        list_path = self.root / "reproduce_list.pth"
        torch.save([1, 2], list_path)
        with self.assertRaises(TypeError):
            module.safe_load_checkpoint(list_path)
        self.assertEqual(torch.serialization.get_safe_globals(), [])
        self.assertIn("weights_only=True", SAFE_LOAD_DESCRIPTION)


class ArchitectureLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="mediscan_arch_loaders_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(torch.serialization.clear_safe_globals)

    def test_01_all_three_architectures_strict_safe_load(self) -> None:
        for architecture in cfg.SUPPORTED_ARCHITECTURES:
            with self.subTest(architecture=architecture):
                payload = _synthetic_checkpoint_payload(architecture)
                checkpoint_path = self.root / f"{architecture}.pth"
                torch.save(payload, checkpoint_path)
                loaded = safe_load_checkpoint_payload(checkpoint_path)
                spec = validate_five_class_checkpoint_metadata(
                    loaded, architecture=architecture
                )
                validate_five_class_checkpoint_state_dict(loaded, spec)
                model, loaded_spec = load_five_class_model_from_checkpoint(
                    loaded, architecture=architecture
                )
                self.assertEqual(loaded_spec.key, architecture)
                self.assertEqual(model.proposal_architecture_key, architecture)
                self.assertEqual(model.proposal_class_names, list(cfg.CLASS_NAMES))
                loaded_state = model.state_dict()
                self.assertEqual(set(loaded_state), set(payload["model_state_dict"]))
                for key, saved in payload["model_state_dict"].items():
                    self.assertTrue(
                        torch.equal(loaded_state[key].cpu(), saved.cpu()), key
                    )
                head_prefix = f"{spec.classifier_attribute}.1"
                self.assertIn(f"{head_prefix}.weight", loaded_state)
                self.assertEqual(
                    tuple(loaded_state[f"{head_prefix}.weight"].shape),
                    (cfg.NUM_CLASSES, spec.classifier_in_features),
                )
                self.assertEqual(
                    tuple(loaded_state[f"{head_prefix}.bias"].shape),
                    (cfg.NUM_CLASSES,),
                )
                del model, loaded, payload

    def test_02_architecture_mismatch_and_bad_head_are_rejected(self) -> None:
        payload = _synthetic_checkpoint_payload("mobilenet_v3_large")
        with self.assertRaises(CheckpointError) as caught:
            load_five_class_model_from_checkpoint(payload, architecture="resnet50")
        self.assertIn("architecture", str(caught.exception))

        missing_head = copy.deepcopy(payload)
        missing_head["model_state_dict"].pop("classifier.1.bias")
        with self.assertRaises(CheckpointError) as caught:
            load_five_class_model_from_checkpoint(
                missing_head, architecture="mobilenet_v3_large"
            )
        self.assertIn("classifier.1.bias", str(caught.exception))

        wrong_shape = copy.deepcopy(payload)
        wrong_shape["model_state_dict"]["classifier.1.weight"] = torch.zeros(
            (cfg.NUM_CLASSES, 7), dtype=torch.float32
        )
        with self.assertRaises(CheckpointError) as caught:
            load_five_class_model_from_checkpoint(
                wrong_shape, architecture="mobilenet_v3_large"
            )
        self.assertIn("shape", str(caught.exception))

        extra_key = copy.deepcopy(payload)
        extra_key["model_state_dict"]["unexpected.extra"] = torch.zeros(1)
        with self.assertRaises(CheckpointError) as caught:
            load_five_class_model_from_checkpoint(
                extra_key, architecture="mobilenet_v3_large"
            )
        self.assertIn("Strict model_state_dict load failed", str(caught.exception))

        nan_payload = copy.deepcopy(payload)
        nan_payload["model_state_dict"]["classifier.1.weight"] = torch.full(
            (cfg.NUM_CLASSES, 960), float("nan"), dtype=torch.float32
        )
        with self.assertRaises(CheckpointError) as caught:
            load_five_class_model_from_checkpoint(
                nan_payload, architecture="mobilenet_v3_large"
            )
        self.assertIn("Non-finite", str(caught.exception))


class LockedTestEvaluatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="mediscan_locked_eval_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(torch.serialization.clear_safe_globals)
        self.fx = _make_synthetic_fixture(self.root / "fixture")
        self.payload = _synthetic_checkpoint_payload("mobilenet_v3_large")
        self.checkpoint_path = self.root / "checkpoint.pth"
        self.checkpoint_sha = _write_payload(self.checkpoint_path, self.payload)
        self.test_csv_sha = _sha256_bytes(self.fx["test_csv"])
        self.output_dir = self.root / "evaluation_output"

    def _argv(
        self,
        *,
        architecture: str = "mobilenet_v3_large",
        checkpoint: Path | None = None,
        checkpoint_sha256: str | None = None,
        test_csv: Path | None = None,
        test_csv_sha256: str | None = None,
        output_dir: Path | None = None,
    ) -> list[str]:
        return _valid_argv(
            architecture=architecture,
            checkpoint=checkpoint or self.checkpoint_path,
            checkpoint_sha256=checkpoint_sha256 or self.checkpoint_sha,
            test_csv=test_csv or self.fx["test_csv"],
            test_csv_sha256=test_csv_sha256 or self.test_csv_sha,
            data_root=self.fx["data_root"],
            output_dir=output_dir or self.output_dir,
        )

    def test_01_successful_evaluation_outputs_predictions_probabilities_metrics_and_manifests(
        self,
    ) -> None:
        code, stdout, stderr = _run_main(self._argv())
        self.assertEqual(code, 0, stderr)
        summary = json.loads(stdout)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["test_samples"], len(cfg.CLASS_NAMES))
        self.assertEqual(summary["test_csv_sha256"], self.test_csv_sha)
        self.assertEqual(summary["checkpoint_sha256"], self.checkpoint_sha)

        output = self.output_dir
        expected_files = {
            "predictions.csv",
            "probabilities.csv",
            "per_class_metrics.csv",
            "confusion_matrix.csv",
            "metrics.json",
            "environment.json",
            "manifest.json",
            "SHA256SUMS.txt",
        }
        self.assertEqual({path.name for path in output.iterdir()}, expected_files)

        with (output / "predictions.csv").open(encoding="utf-8", newline="") as handle:
            predictions = list(csv.DictReader(handle))
        with (output / "probabilities.csv").open(encoding="utf-8", newline="") as handle:
            probabilities_rows = list(csv.DictReader(handle))
        self.assertEqual(len(predictions), len(cfg.CLASS_NAMES))
        self.assertEqual(len(probabilities_rows), len(cfg.CLASS_NAMES))
        y_true: list[int] = []
        y_pred: list[int] = []
        prob_matrix: list[list[float]] = []
        for index, row in enumerate(predictions):
            self.assertEqual(int(row["sample_index"]), index)
            true_index = int(row["true_index"])
            predicted_index = int(row["predicted_index"])
            self.assertEqual(row["true_label"], cfg.CLASS_NAMES[true_index])
            self.assertEqual(row["predicted_label"], cfg.CLASS_NAMES[predicted_index])
            probs = [float(row[f"prob_{name}"]) for name in cfg.CLASS_NAMES]
            self.assertTrue(all(math.isfinite(value) for value in probs))
            self.assertTrue(all(0.0 <= value <= 1.0 for value in probs))
            self.assertAlmostEqual(sum(probs), 1.0, places=5)
            self.assertEqual(int(np.argmax(probs)), predicted_index)
            self.assertAlmostEqual(float(row["confidence"]), max(probs), places=12)
            self.assertEqual(row["correct"], str(predicted_index == true_index))
            y_true.append(true_index)
            y_pred.append(predicted_index)
            prob_matrix.append(probs)
            self.assertEqual(
                [float(row[f"prob_{name}"]) for name in cfg.CLASS_NAMES],
                [
                    float(probabilities_rows[index][f"prob_{name}"])
                    for name in cfg.CLASS_NAMES
                ],
            )

        metrics_document = json.loads(
            (output / "metrics.json").read_text(encoding="utf-8")
        )
        expected_metrics = compute_classification_metrics(
            y_true, y_pred, cfg.CLASS_NAMES
        )
        for field in (
            "accuracy",
            "balanced_accuracy",
            "macro_precision",
            "macro_recall",
            "macro_f1",
        ):
            self.assertAlmostEqual(
                float(metrics_document[field]),
                float(expected_metrics[field]),
                places=12,
            )
            self.assertAlmostEqual(
                float(metrics_document["aggregate"][field]),
                float(expected_metrics[field]),
                places=12,
            )
        self.assertEqual(
            metrics_document["confusion_matrix"], expected_metrics["confusion_matrix"]
        )
        self.assertEqual(metrics_document["support"], len(cfg.CLASS_NAMES))
        for name in cfg.CLASS_NAMES:
            self.assertEqual(
                metrics_document["per_class"][name],
                expected_metrics["per_class"][name],
            )
        selection = metrics_document["selection_policy"]
        self.assertTrue(selection["single_frozen_checkpoint"])
        self.assertFalse(selection["checkpoint_selection_performed"])
        self.assertFalse(selection["threshold_tuning_performed"])
        self.assertFalse(selection["test_metrics_used_for_model_selection"])

        with (output / "per_class_metrics.csv").open(
            encoding="utf-8", newline=""
        ) as handle:
            per_class_rows = list(csv.DictReader(handle))
        self.assertEqual(len(per_class_rows), cfg.NUM_CLASSES)
        for index, row in enumerate(per_class_rows):
            name = cfg.CLASS_NAMES[index]
            self.assertEqual(row["class_name"], name)
            self.assertEqual(int(row["class_index"]), index)
            self.assertEqual(
                int(row["support"]), expected_metrics["per_class"][name]["support"]
            )
            self.assertAlmostEqual(
                float(row["precision"]),
                expected_metrics["per_class"][name]["precision"],
                places=12,
            )
            self.assertAlmostEqual(
                float(row["f1"]), expected_metrics["per_class"][name]["f1"], places=12
            )
        with (output / "confusion_matrix.csv").open(
            encoding="utf-8", newline=""
        ) as handle:
            cm_rows = list(csv.DictReader(handle))
        self.assertEqual(len(cm_rows), cfg.NUM_CLASSES)
        for i, row in enumerate(cm_rows):
            self.assertEqual(row["true_label"], cfg.CLASS_NAMES[i])
            for j, name in enumerate(cfg.CLASS_NAMES):
                self.assertEqual(
                    int(row[name]), expected_metrics["confusion_matrix"][i][j]
                )

        environment = json.loads(
            (output / "environment.json").read_text(encoding="utf-8")
        )
        self.assertEqual(environment["device_used"], "cpu")
        self.assertEqual(environment["evaluation"]["device_used"], "cpu")
        self.assertTrue(environment["evaluation"]["cpu_only"])
        self.assertTrue(environment["evaluation"]["inference_settings"]["eval_mode"])
        self.assertTrue(environment["evaluation"]["inference_settings"]["torch_no_grad"])
        self.assertTrue(environment["evaluation"]["inference_settings"]["float32"])
        self.assertFalse(
            environment["preprocessing"]["stochastic_augmentation"]
        )
        self.assertEqual(environment["preprocessing"]["center_crop"], [300, 300])
        self.assertEqual(environment["preprocessing"]["imagenet_mean"], [0.485, 0.456, 0.406])
        self.assertEqual(environment["preprocessing"]["imagenet_std"], [0.229, 0.224, 0.225])
        self.assertTrue(environment["checkpoint_validation"]["strict_state_dict_load"])
        self.assertTrue(
            environment["checkpoint_validation"]["safe_load"]["weights_only"]
        )
        self.assertEqual(
            environment["inputs"]["test_csv"]["path"], str(self.fx["test_csv"].resolve())
        )
        self.assertFalse(environment["inputs"]["test_csv"]["auto_discovery_used"])
        self.assertFalse(
            environment["inputs"]["test_csv"]["train_or_validation_loaded"]
        )
        self.assertEqual(
            environment["inputs"]["test_csv"]["class_counts"],
            {name: 1 for name in cfg.CLASS_NAMES},
        )
        self.assertTrue(environment["inputs"]["test_csv"]["image_sha256_verified"])
        self.assertEqual(
            environment["inputs"]["test_csv"]["verified_images"],
            len(cfg.CLASS_NAMES),
        )
        self.assertTrue(
            environment["checkpoint_validation"]["required_metadata_complete"]
        )
        self.assertEqual(
            [
                path.name
                for path in self.root.iterdir()
                if path.name.startswith(".evaluation_output.tmp-")
            ],
            [],
        )

        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        sums_lines = (output / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines()
        sums_map = {
            line.split("  ", 1)[1]: line.split("  ", 1)[0] for line in sums_lines
        }
        self.assertEqual(
            set(sums_map), set(manifest["files"]) | {"manifest.json"}
        )
        for name, metadata in manifest["files"].items():
            self.assertEqual(metadata["sha256"], _sha256_bytes(output / name))
            self.assertEqual(metadata["bytes"], (output / name).stat().st_size)
            self.assertEqual(sums_map[name], metadata["sha256"])
        self.assertEqual(sums_map["manifest.json"], _sha256_bytes(output / "manifest.json"))

    def test_02_overwrite_is_refused_without_touching_existing_output(self) -> None:
        self.output_dir.mkdir()
        sentinel = self.output_dir / "sentinel.txt"
        sentinel.write_text("keep me", encoding="utf-8")
        code, _, stderr = _run_main(self._argv())
        self.assertEqual(code, 1)
        self.assertIn("overwrite", stderr.lower())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me")
        self.assertEqual({p.name for p in self.output_dir.iterdir()}, {"sentinel.txt"})

    def test_03_invalid_hashes_are_rejected_before_loading_test_csv_content(self) -> None:
        with mock.patch.object(
            evaluator,
            "read_locked_test_split",
            side_effect=AssertionError("test CSV must not be parsed before hashes validate"),
        ):
            code, _, stderr = _run_main(
                self._argv(checkpoint_sha256="0" * 64)
            )
            self.assertEqual(code, 1)
            self.assertIn("Checkpoint SHA-256 mismatch", stderr)
            self.assertFalse(self.output_dir.exists())

            code, _, stderr = _run_main(self._argv(test_csv_sha256="f" * 64))
            self.assertEqual(code, 1)
            self.assertIn("Locked-test CSV SHA-256 mismatch", stderr)
            self.assertFalse(self.output_dir.exists())

            code, _, stderr = _run_main(self._argv(checkpoint_sha256="not-a-sha"))
            self.assertEqual(code, 1)
            self.assertIn("64 hexadecimal", stderr)
            self.assertFalse(self.output_dir.exists())

            code, _, stderr = _run_main(
                self._argv(test_csv_sha256="1234")
            )
            self.assertEqual(code, 1)
            self.assertIn("64 hexadecimal", stderr)
            self.assertFalse(self.output_dir.exists())

    def test_04_required_cli_inputs_no_auto_discovery_and_no_train_validation_flags(self) -> None:
        parser = evaluator.build_parser()
        base = [
            "--architecture",
            "mobilenet_v3_large",
            "--checkpoint",
            str(self.checkpoint_path),
            "--expected-checkpoint-sha256",
            self.checkpoint_sha,
            "--data-root",
            str(self.fx["data_root"]),
            "--output-dir",
            str(self.output_dir),
        ]
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                parser.parse_args(base)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--test-csv", stderr.getvalue())
        self.assertIn("--expected-test-csv-sha256", stderr.getvalue())

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(
                    base
                    + [
                        "--test-csv",
                        str(self.fx["test_csv"]),
                        "--expected-test-csv-sha256",
                        self.test_csv_sha,
                        "--train-csv",
                        str(self.fx["test_csv"]),
                    ]
                )
        self.assertFalse(self.output_dir.exists())

    def test_05_metadata_class_order_head_and_finite_rejections(self) -> None:
        mutations: list[tuple[str, callable, str]] = []
        mutations.append(
            (
                "class_names_reversed",
                lambda p: p.__setitem__(
                    "class_names", list(reversed(p["class_names"]))
                ),
                "class_names",
            )
        )
        mutations.append(
            (
                "num_classes_wrong",
                lambda p: p.__setitem__("num_classes", 6),
                "num_classes",
            )
        )
        mutations.append(
            (
                "architecture_wrong",
                lambda p: p.__setitem__(
                    "architecture", "torchvision.models.resnet50"
                ),
                "architecture",
            )
        )
        mutations.append(
            (
                "config_class_order_reversed",
                lambda p: p["config"].__setitem__(
                    "class_order", list(reversed(p["config"]["class_order"]))
                ),
                "class_order",
            )
        )
        mutations.append(
            (
                "config_head_out_features_wrong",
                lambda p: p["config"]["model"]["classifier"].__setitem__(
                    "out_features", 6
                ),
                "out_features",
            )
        )
        mutations.append(
            (
                "missing_classifier_bias",
                lambda p: p["model_state_dict"].pop("classifier.1.bias"),
                "classifier.1.bias",
            )
        )
        mutations.append(
            (
                "nonfinite_classifier_weight",
                lambda p: p["model_state_dict"].__setitem__(
                    "classifier.1.weight",
                    torch.full((5, 960), float("inf"), dtype=torch.float32),
                ),
                "Non-finite",
            )
        )
        mutations.append(
            (
                "nonfinite_backbone_weight",
                lambda p: p["model_state_dict"].__setitem__(
                    next(
                        key
                        for key, value in p["model_state_dict"].items()
                        if value.is_floating_point()
                    ),
                    torch.full((1,), float("nan"), dtype=torch.float32),
                ),
                "Non-finite",
            )
        )
        mutations.append(
            (
                "extra_state_key",
                lambda p: p["model_state_dict"].__setitem__(
                    "unexpected.extra", torch.zeros(1, dtype=torch.float32)
                ),
                "Strict model_state_dict load failed",
            )
        )
        mutations.append(
            (
                "wrong_architecture_for_cli",
                lambda p: p.__setitem__("architecture", "torchvision.models.resnet50"),
                "architecture",
            )
        )
        mutations.append(
            (
                "nonfinite_best_val_macro_f1",
                lambda p: p.__setitem__("best_val_macro_f1", float("nan")),
                "best_val_macro_f1",
            )
        )

        for index, (label, mutate, expected_substring) in enumerate(mutations):
            with self.subTest(mutation=label):
                payload = copy.deepcopy(self.payload)
                mutate(payload)
                checkpoint = self.root / f"mutated_{index}.pth"
                checkpoint_sha = _write_payload(checkpoint, payload)
                output = self.root / f"mutated_output_{index}"
                argv = self._argv(
                    checkpoint=checkpoint,
                    checkpoint_sha256=checkpoint_sha,
                    output_dir=output,
                )
                if label == "nonfinite_backbone_weight":
                    # Mutation only touches the first floating state-dict tensor;
                    # safe load/validation still rejects it as non-finite.
                    argv = self._argv(
                        checkpoint=checkpoint,
                        checkpoint_sha256=checkpoint_sha,
                        output_dir=output,
                    )
                code, _, stderr = _run_main(argv)
                self.assertEqual(code, 1, label)
                self.assertIn(expected_substring, stderr, label)
                self.assertFalse(output.exists(), label)

    def test_06_invalid_split_paths_and_partition_metadata_rejected(self) -> None:
        train_path = self.root / "train.csv"
        shutil.copyfile(self.fx["test_csv"], train_path)
        train_sha = _sha256_bytes(train_path)
        validation_path = self.root / "validation.csv"
        shutil.copyfile(self.fx["test_csv"], validation_path)
        validation_sha = _sha256_bytes(validation_path)

        for path, digest, label in (
            (train_path, train_sha, "train_filename"),
            (validation_path, validation_sha, "validation_filename"),
        ):
            with self.subTest(case=label):
                output = self.root / f"bad_split_output_{label}"
                code, _, stderr = _run_main(
                    self._argv(
                        test_csv=path,
                        test_csv_sha256=digest,
                        output_dir=output,
                    )
                )
                self.assertEqual(code, 1)
                self.assertIn("Refusing", stderr)
                self.assertFalse(output.exists())

        base_rows = self.fx["rows"]
        cases: list[tuple[str, list[dict[str, str]], str]] = []
        for partition in ("train", "validation", "heldout"):
            rows = copy.deepcopy(base_rows)
            rows[0]["partition"] = partition
            cases.append(
                (
                    f"partition_{partition}",
                    rows,
                    "partition",
                )
            )
        rows = copy.deepcopy(base_rows)
        rows[0]["relative_path"] = "../escape.png"
        cases.append(("path_traversal", rows, "image path"))
        rows = copy.deepcopy(base_rows)
        rows[0]["relative_path"] = "class_0/missing.png"
        cases.append(("missing_image", rows, "image path"))
        rows = copy.deepcopy(base_rows)
        rows[0]["sha256"] = "abc"
        cases.append(("bad_sha_format", rows, "sha256"))
        rows = copy.deepcopy(base_rows)
        rows[1]["relative_path"] = rows[0]["relative_path"]
        cases.append(("duplicate_relative_path", rows, "duplicate relative_path"))
        rows = copy.deepcopy(base_rows)
        rows = rows[:-1]
        cases.append(("missing_class", rows, "missing class"))
        rows = copy.deepcopy(base_rows)
        rows[0]["label_status"] = "DIFFERENT_STATUS"
        cases.append(("mixed_label_status", rows, "label_status"))

        for index, (label, rows, expected_substring) in enumerate(cases):
            with self.subTest(case=label):
                csv_path = self.root / f"bad_test_{index}.csv"
                _write_csv(csv_path, rows)
                digest = _sha256_bytes(csv_path)
                output = self.root / f"bad_test_output_{index}"
                code, _, stderr = _run_main(
                    self._argv(
                        test_csv=csv_path,
                        test_csv_sha256=digest,
                        output_dir=output,
                    )
                )
                self.assertEqual(code, 1, label)
                self.assertIn(expected_substring.lower(), stderr.lower(), label)
                self.assertFalse(output.exists(), label)

    def test_07_unsupported_and_malicious_payloads_rejected_without_execution(self) -> None:
        marker = self.root / "malicious_marker.txt"
        malicious_checkpoint = self.root / "malicious.pth"
        torch.save(_MaliciousPayload(marker), malicious_checkpoint)
        malicious_sha = _sha256_bytes(malicious_checkpoint)
        output = self.root / "malicious_output"
        code, _, stderr = _run_main(
            self._argv(
                checkpoint=malicious_checkpoint,
                checkpoint_sha256=malicious_sha,
                output_dir=output,
            )
        )
        self.assertEqual(code, 1)
        self.assertIn("weights_only=True", stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(output.exists())
        self.assertEqual(torch.serialization.get_safe_globals(), [])

        corrupt_checkpoint = self.root / "corrupt.pth"
        corrupt_sha = _write_text_checkpoint(
            corrupt_checkpoint, "this is not a torch checkpoint"
        )
        output2 = self.root / "corrupt_output"
        code, _, stderr = _run_main(
            self._argv(
                checkpoint=corrupt_checkpoint,
                checkpoint_sha256=corrupt_sha,
                output_dir=output2,
            )
        )
        self.assertEqual(code, 1)
        self.assertIn("weights_only=True", stderr)
        self.assertFalse(output2.exists())
        self.assertEqual(torch.serialization.get_safe_globals(), [])

    def test_08_test_isolation_uses_explicit_test_csv_and_not_training_loader(self) -> None:
        train_sibling = self.root / "train.csv"
        validation_sibling = self.root / "validation.csv"
        train_sibling.write_text("do not read", encoding="utf-8")
        validation_sibling.write_text("do not read", encoding="utf-8")
        train_hash_before = _sha256_bytes(train_sibling)
        validation_hash_before = _sha256_bytes(validation_sibling)

        with mock.patch.object(
            data_module,
            "load_split_csv",
            side_effect=AssertionError("training split loader must not be called"),
        ):
            code, stdout, stderr = _run_main(self._argv())
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["status"], "completed")
        self.assertEqual(_sha256_bytes(train_sibling), train_hash_before)
        self.assertEqual(_sha256_bytes(validation_sibling), validation_hash_before)

        environment = json.loads(
            (self.output_dir / "environment.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            environment["inputs"]["test_csv"]["path"],
            str(self.fx["test_csv"].resolve()),
        )
        self.assertTrue(environment["inputs"]["test_csv"]["explicit_path_supplied"])
        self.assertFalse(environment["inputs"]["test_csv"]["auto_discovery_used"])
        self.assertFalse(
            environment["inputs"]["test_csv"]["train_or_validation_loaded"]
        )
        self.assertEqual(environment["inputs"]["test_csv"]["partition"], "test")
        with (self.output_dir / "predictions.csv").open(
            encoding="utf-8", newline=""
        ) as handle:
            predictions = list(csv.DictReader(handle))
        self.assertEqual(
            [row["relative_path"] for row in predictions],
            [row["relative_path"] for row in self.fx["rows"]],
        )

    def test_10_evaluator_supports_all_three_architectures(self) -> None:
        for architecture in cfg.SUPPORTED_ARCHITECTURES:
            with self.subTest(architecture=architecture):
                payload = _synthetic_checkpoint_payload(architecture)
                checkpoint = self.root / f"all_arch_{architecture}.pth"
                checkpoint_sha = _write_payload(checkpoint, payload)
                output = self.root / f"all_arch_output_{architecture}"
                code, stdout, stderr = _run_main(
                    self._argv(
                        architecture=architecture,
                        checkpoint=checkpoint,
                        checkpoint_sha256=checkpoint_sha,
                        output_dir=output,
                    )
                )
                self.assertEqual(code, 0, f"{architecture}: {stderr}")
                summary = json.loads(stdout)
                self.assertEqual(summary["status"], "completed")
                self.assertEqual(summary["architecture_key"], architecture)
                environment = json.loads(
                    (output / "environment.json").read_text(encoding="utf-8")
                )
                self.assertEqual(
                    environment["checkpoint_validation"]["architecture_key"],
                    architecture,
                )
                self.assertGreater(
                    environment["checkpoint_validation"]["parameter_count"], 0
                )
                self.assertTrue(
                    environment["checkpoint_validation"]["strict_state_dict_load"]
                )
                del payload

    def test_11_evaluator_architecture_mismatch_rejected(self) -> None:
        code, _, stderr = _run_main(self._argv(architecture="resnet50"))
        self.assertEqual(code, 1)
        self.assertIn("architecture", stderr)
        self.assertFalse(self.output_dir.exists())

    def test_09_label_status_mismatch_between_checkpoint_and_test_csv_rejected(self) -> None:
        rows = copy.deepcopy(self.fx["rows"])
        for row in rows:
            row["label_status"] = "OTHER_LABEL_STATUS"
        csv_path = self.root / "other_status.csv"
        _write_csv(csv_path, rows)
        digest = _sha256_bytes(csv_path)
        output = self.root / "label_status_output"
        code, _, stderr = _run_main(
            self._argv(
                test_csv=csv_path,
                test_csv_sha256=digest,
                output_dir=output,
            )
        )
        self.assertEqual(code, 1)
        self.assertIn("label_status", stderr)
        self.assertFalse(output.exists())

    def test_12_evaluation_requires_complete_checkpoint_metadata(self) -> None:
        missing_keys = (
            "format_version",
            "architecture",
            "num_classes",
            "class_names",
            "config",
            "label_status",
            "epoch",
            "best_epoch",
        )
        for index, key in enumerate(missing_keys):
            with self.subTest(missing=key):
                payload = copy.deepcopy(self.payload)
                payload.pop(key)
                checkpoint = self.root / f"missing_meta_{index}.pth"
                checkpoint_sha = _write_payload(checkpoint, payload)
                output = self.root / f"missing_meta_output_{index}"
                code, _, stderr = _run_main(
                    self._argv(
                        checkpoint=checkpoint,
                        checkpoint_sha256=checkpoint_sha,
                        output_dir=output,
                    )
                )
                self.assertEqual(code, 1, key)
                self.assertIn("missing required key", stderr, key)
                self.assertNotIn("Traceback", stderr, key)
                self.assertFalse(output.exists(), key)

        config_missing_cases = (
            ("class_order", "missing required evaluation key"),
            ("label_status", "missing required evaluation key"),
            ("model", "missing required evaluation key"),
            ("class_to_index", "class index mapping"),
        )
        for index, (key, expected) in enumerate(config_missing_cases):
            with self.subTest(missing_config=key):
                payload = copy.deepcopy(self.payload)
                payload["config"].pop(key)
                checkpoint = self.root / f"missing_config_{index}.pth"
                checkpoint_sha = _write_payload(checkpoint, payload)
                output = self.root / f"missing_config_output_{index}"
                code, _, stderr = _run_main(
                    self._argv(
                        checkpoint=checkpoint,
                        checkpoint_sha256=checkpoint_sha,
                        output_dir=output,
                    )
                )
                self.assertEqual(code, 1, key)
                self.assertIn(expected, stderr, key)
                self.assertNotIn("Traceback", stderr, key)
                self.assertFalse(output.exists(), key)

        malformed_cases = (
            (
                "unhashable_architecture",
                lambda p: p.__setitem__("architecture", []),
                "architecture",
            ),
            (
                "unhashable_config",
                lambda p: p.__setitem__("config", []),
                "config",
            ),
            (
                "unhashable_label_status",
                lambda p: p.__setitem__("label_status", []),
                "label_status",
            ),
            (
                "unhashable_format_version",
                lambda p: p.__setitem__("format_version", []),
                "format_version",
            ),
            (
                "unhashable_epoch",
                lambda p: p.__setitem__("epoch", []),
                "epoch",
            ),
            (
                "unhashable_best_epoch",
                lambda p: p.__setitem__("best_epoch", []),
                "best_epoch",
            ),
            (
                "wrong_top_level_class_to_idx",
                lambda p: p.__setitem__("class_to_idx", {"Eczema": 1}),
                "class_to_idx",
            ),
            (
                "wrong_config_class_to_index",
                lambda p: p["config"].__setitem__(
                    "class_to_index", {"Eczema": 1}
                ),
                "class_to_index",
            ),
        )
        for index, (label, mutate, expected) in enumerate(malformed_cases):
            with self.subTest(malformed=label):
                payload = copy.deepcopy(self.payload)
                mutate(payload)
                checkpoint = self.root / f"malformed_meta_{index}.pth"
                checkpoint_sha = _write_payload(checkpoint, payload)
                output = self.root / f"malformed_meta_output_{index}"
                code, _, stderr = _run_main(
                    self._argv(
                        checkpoint=checkpoint,
                        checkpoint_sha256=checkpoint_sha,
                        output_dir=output,
                    )
                )
                self.assertEqual(code, 1, label)
                self.assertIn(expected, stderr, label)
                self.assertNotIn("Traceback", stderr, label)
                self.assertFalse(output.exists(), label)

    def test_13_image_hash_mismatch_rejected_before_inference(self) -> None:
        relative_path = self.fx["rows"][0]["relative_path"]
        image_path = self.fx["data_root"] / relative_path
        Image.new("RGB", (24, 24), color=(1, 2, 3)).save(image_path)
        with mock.patch.object(
            evaluator,
            "load_five_class_model_from_checkpoint",
            side_effect=AssertionError(
                "inference must not begin before image hash verification"
            ),
        ):
            code, _, stderr = _run_main(self._argv())
        self.assertEqual(code, 1)
        self.assertIn("image SHA-256 mismatch", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertFalse(self.output_dir.exists())

    def test_14_atomic_publish_cleans_staging_on_write_failure(self) -> None:
        original_write = evaluator._write_csv
        calls = {"count": 0}

        def flaky_write(path, fieldnames, rows):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("simulated disk failure")
            return original_write(path, fieldnames, rows)

        with mock.patch.object(evaluator, "_write_csv", side_effect=flaky_write):
            code, _, stderr = _run_main(self._argv())
        self.assertEqual(code, 1)
        self.assertIn("simulated disk failure", stderr)
        self.assertFalse(self.output_dir.exists())
        self.assertEqual(
            [
                path.name
                for path in self.root.iterdir()
                if path.name.startswith(".evaluation_output.tmp-")
            ],
            [],
        )

    def test_15_atomic_publish_verifies_artifacts_and_cleans_on_tamper(self) -> None:
        real_verify = evaluator._verify_staged_output
        observed: dict[str, Path] = {}

        def tampering_verify(directory: Path) -> None:
            observed["directory"] = directory
            self.assertFalse(self.output_dir.exists())
            target = directory / "predictions.csv"
            data = target.read_bytes()
            replacement = b"X" if data[:1] != b"X" else b"Y"
            target.write_bytes(replacement + data[1:])
            real_verify(directory)

        with mock.patch.object(
            evaluator, "_verify_staged_output", side_effect=tampering_verify
        ):
            code, _, stderr = _run_main(self._argv())
        self.assertEqual(code, 1)
        self.assertIn("SHA-256 mismatch", stderr)
        self.assertFalse(self.output_dir.exists())
        self.assertNotEqual(observed.get("directory"), self.output_dir)
        self.assertEqual(
            [
                path.name
                for path in self.root.iterdir()
                if path.name.startswith(".evaluation_output.tmp-")
            ],
            [],
        )

    def test_16_atomic_publish_refuses_target_created_before_publish(self) -> None:
        real_verify = evaluator._verify_staged_output
        sentinel_text = "appeared before publish"

        def create_target(directory: Path) -> None:
            real_verify(directory)
            self.output_dir.mkdir()
            (self.output_dir / "sentinel.txt").write_text(
                sentinel_text, encoding="utf-8"
            )

        with mock.patch.object(
            evaluator, "_verify_staged_output", side_effect=create_target
        ):
            code, _, stderr = _run_main(self._argv())
        self.assertEqual(code, 1)
        self.assertIn("Refusing to overwrite existing output directory", stderr)
        self.assertEqual(
            (self.output_dir / "sentinel.txt").read_text(encoding="utf-8"),
            sentinel_text,
        )
        self.assertEqual(
            {path.name for path in self.output_dir.iterdir()}, {"sentinel.txt"}
        )
        self.assertEqual(
            [
                path.name
                for path in self.root.iterdir()
                if path.name.startswith(".evaluation_output.tmp-")
            ],
            [],
        )


if __name__ == "__main__":
    unittest.main()
