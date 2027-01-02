"""Synthetic checks for the fail-closed five-stage wound readiness audit."""

from __future__ import annotations

import json
import sys

import pytest
from PIL import Image

from wound_research import stage_readiness as readiness

STAGES = readiness.STAGES


def write_image(path, size=(8, 6), color=(1, 2, 3)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)


def valid_dataset(root, *, colors=True):
    rows = []
    pairs = [(split, stage) for split in ("train", "val", "test") for stage in STAGES]
    for index, (split, stage) in enumerate(pairs, start=1):
        relative = f"{split}/{stage}/image_{index}.png"
        color = (
            (index * 13 % 256, index * 29 % 256, index * 47 % 256)
            if colors
            else (1, 2, 3)
        )
        write_image(root / relative, color=color)
        rows.append(
            dict(
                image_path=relative,
                stage=stage,
                split=split,
                patient_id=f"P-{split}-{stage}",
                visit_id=f"V-{split}-{stage}",
            )
        )
    return rows


def valid_manifest(rows):
    return dict(
        label_provenance="Synthetic fixture created for unit tests; not clinical labels.",
        patient_identity_verified=True,
        stage_definitions={
            stage: f"Synthetic test definition for {stage}." for stage in STAGES
        },
        rows=rows,
    )


def write_manifest(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_canonical_stage_excludes_ambiguous_healing():
    assert readiness.canonical_stage("Fresh") == "Fresh"
    assert readiness.canonical_stage(" non_healing ") == "Chronic"
    assert readiness.canonical_stage("Granulation") == "Granulating"
    assert readiness.canonical_stage("Healed") == "Healed"
    assert readiness.canonical_stage("healing") is None
    assert readiness.canonical_stage("Healing") is None
    assert readiness.canonical_stage(None) is None


def test_complete_manifest_is_ready_but_research_only(tmp_path):
    root = tmp_path / "dataset"
    rows = valid_dataset(root)
    manifest = write_manifest(tmp_path / "manifest.json", valid_manifest(rows))
    report = readiness.audit_dataset(root, manifest)

    assert report["blockers"] == []
    assert report["training_ready"] is True
    assert report["clinical_ready"] is False
    assert report["five_stage_model_trained"] is False
    assert report["stage_inference_enabled"] is False
    assert report["limitations"]
    assert report["image_files"] == report["decoded_images"] == 15
    assert report["counts_all"] == {stage: 3 for stage in STAGES}
    for split in ("train", "val", "test"):
        assert report["counts_by_split"][split] == {stage: 1 for stage in STAGES}
    assert report["missing_classes_overall"] == []
    assert report["missing_classes_by_split"] == {
        split: [] for split in ("train", "val", "test")
    }
    assert report["duplicate_summary"]["exact_groups"] == 0
    assert report["identity_checks"] == dict(
        patients=15,
        visits=15,
        patient_cross_split_count=0,
        visit_cross_split_count=0,
        visit_multiple_patient_count=0,
    )
    summary = report["manifest"]
    assert summary["valid"] is True
    assert summary["row_count"] == summary["matched_rows"] == 15
    assert len(summary["sha256"]) == 64
    assert summary["patient_identity_verified"] is True
    assert summary["label_provenance"].startswith("Synthetic fixture")
    assert set(summary["stage_definitions"]) == set(STAGES)
    assert summary["missing_manifest_files"] == []
    assert summary["images_missing_from_manifest"] == []


def test_folder_only_dataset_is_not_ready(tmp_path):
    root = tmp_path / "dataset"
    valid_dataset(root)
    report = readiness.audit_dataset(root)

    assert report["counts_all"] == {stage: 3 for stage in STAGES}
    assert report["training_ready"] is False
    assert report["blockers"] == [
        "label_provenance_missing",
        "patient_identity_unverified",
        "stage_definitions_missing",
    ]
    assert report["manifest"]["provided"] is False


def test_healing_folder_and_manifest_label_are_rejected(tmp_path):
    root = tmp_path / "folder"
    write_image(root / "train" / "Healing" / "ambiguous.png")
    write_image(root / "train" / "Healed" / "healed.png", color=(9, 9, 9))
    report = readiness.audit_dataset(root)
    assert report["healing_label_directories"] == ["Healing"]
    assert report["counts_all"]["Healed"] == 1
    assert report["counts_all"]["Fresh"] == 0
    assert "healing_is_not_healed" in report["blockers"]
    assert "unmapped_stage_labels" in report["blockers"]
    assert report["training_ready"] is False

    root = tmp_path / "manifest"
    rows = valid_dataset(root)
    for row in rows:
        if row["stage"] == "Healed" and row["split"] == "train":
            row["stage"] = "Healing"
    manifest = write_manifest(tmp_path / "manifest.json", valid_manifest(rows))
    report = readiness.audit_dataset(root, manifest)
    assert report["counts_all"]["Healed"] == 2
    assert report["manifest"]["invalid_stage_rows"] == 1
    assert report["manifest"]["matched_rows"] == 14
    assert "healing_is_not_healed" in report["blockers"]
    assert "unmapped_manifest_stage" in report["blockers"]
    assert "unmapped_stage_labels" in report["blockers"]
    assert report["training_ready"] is False


def test_invalid_images_and_paths_are_counted(tmp_path):
    root = tmp_path / "dataset"
    rows = valid_dataset(root)
    (root / "train" / "Fresh" / "broken.png").write_bytes(b"not an image")
    manifest = write_manifest(tmp_path / "manifest.json", valid_manifest(rows))
    report = readiness.audit_dataset(root, manifest)

    assert report["image_files"] == 16
    assert report["decoded_images"] == 15
    # The broken file fails decoding before it enters the scanned pool.
    assert report["invalid_images"] == ["train/Fresh/broken.png"]
    assert "invalid_images" in report["blockers"]
    assert report["training_ready"] is False


def test_duplicate_detection_separates_class_split_and_dimensions(tmp_path):
    def run(name, make):
        root = tmp_path / name
        make(root)
        return readiness.audit_dataset(root)

    def same_class(root):
        write_image(root / "train" / "Fresh" / "a.png")
        write_image(root / "train" / "Fresh" / "b.png")

    report = run("same", same_class)
    assert report["duplicate_summary"] == dict(
        exact_groups=1,
        cross_class_groups=0,
        cross_split_groups=0,
        within_class_split_groups=1,
    )
    assert {"exact_duplicate_images"} <= set(report["blockers"])
    assert "cross_class_duplicate_images" not in report["blockers"]
    assert "cross_split_duplicate_images" not in report["blockers"]

    def cross_class(root):
        write_image(root / "train" / "Fresh" / "a.png")
        write_image(root / "train" / "Healed" / "b.png")

    report = run("class", cross_class)
    assert report["duplicate_summary"]["cross_class_groups"] == 1
    assert {"exact_duplicate_images", "cross_class_duplicate_images"} <= set(
        report["blockers"]
    )

    def cross_split(root):
        write_image(root / "train" / "Fresh" / "a.png")
        write_image(root / "val" / "Fresh" / "b.png")

    report = run("split", cross_split)
    assert report["duplicate_summary"]["cross_split_groups"] == 1
    assert {"exact_duplicate_images", "cross_split_duplicate_images"} <= set(
        report["blockers"]
    )

    def transposed(root):
        write_image(root / "train" / "Fresh" / "a.png", size=(8, 6))
        write_image(root / "val" / "Fresh" / "b.png", size=(6, 8), color=(1, 2, 3))

    report = run("dimensions", transposed)
    assert report["duplicate_summary"]["exact_groups"] == 0
    assert "exact_duplicate_images" not in report["blockers"]


def test_manifest_leakage_and_conflicting_visits(tmp_path):
    root = tmp_path / "dataset"
    rows = valid_dataset(root)
    by_key = {(row["split"], row["stage"]): row for row in rows}
    by_key["train", "Fresh"]["patient_id"] = "P-shared"
    by_key["val", "Fresh"]["patient_id"] = "P-shared"
    by_key["train", "Granulating"]["visit_id"] = "V-shared"
    by_key["test", "Granulating"]["visit_id"] = "V-shared"
    by_key["train", "Granulating"]["patient_id"] = "P-shared"
    by_key["test", "Granulating"]["patient_id"] = "P-shared"
    by_key["train", "Infected"]["visit_id"] = "V-multi"
    by_key["train", "Chronic"]["visit_id"] = "V-multi"
    by_key["train", "Infected"]["patient_id"] = "P-multi-a"
    by_key["train", "Chronic"]["patient_id"] = "P-multi-b"
    manifest = write_manifest(tmp_path / "manifest.json", valid_manifest(rows))
    report = readiness.audit_dataset(root, manifest)

    assert report["identity_checks"]["patient_cross_split_count"] == 1
    assert report["identity_checks"]["visit_cross_split_count"] == 1
    assert report["identity_checks"]["visit_multiple_patient_count"] == 1
    assert {
        "patient_crosses_splits",
        "visit_crosses_splits",
        "visit_multiple_patients",
    } <= set(report["blockers"])
    assert report["training_ready"] is False


def test_manifest_mismatch_missing_metadata_and_bad_paths(tmp_path):
    root = tmp_path / "dataset"
    rows = valid_dataset(root)
    by_key = {(row["split"], row["stage"]): row for row in rows}
    by_key["train", "Fresh"]["stage"] = "Healed"
    by_key["train", "Fresh"]["split"] = "val"
    rows.append(
        dict(
            image_path="../outside.png",
            stage="Fresh",
            split="train",
            patient_id="P-x",
            visit_id="V-x",
        )
    )
    payload = valid_manifest(rows)
    payload["label_provenance"] = ""
    payload["patient_identity_verified"] = "yes"
    del payload["stage_definitions"]["Healed"]
    manifest = write_manifest(tmp_path / "manifest.json", payload)
    report = readiness.audit_dataset(root, manifest)

    assert {
        "manifest_folder_label_mismatch",
        "manifest_folder_split_mismatch",
        "label_provenance_missing",
        "patient_identity_unverified",
        "stage_definitions_incomplete",
    } <= set(report["blockers"])
    assert report["manifest"]["duplicate_or_invalid_rows"] == 1
    assert report["manifest"]["invalid_identity_rows"] == 0
    assert report["training_ready"] is False

    missing = valid_manifest(valid_dataset(tmp_path / "other"))
    missing["rows"] = missing["rows"][:-1]
    missing_path = write_manifest(tmp_path / "missing.json", missing)
    report = readiness.audit_dataset(tmp_path / "other", missing_path)
    assert report["manifest"]["images_missing_from_manifest"] == [
        "test/Healed/image_15.png"
    ]
    assert "images_missing_from_manifest" in report["blockers"]

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    report = readiness.audit_dataset(tmp_path / "other", broken)
    assert report["manifest"]["valid"] is False
    assert report["manifest"]["matched_rows"] == 0
    assert "manifest_unreadable" in report["blockers"]
    assert report["training_ready"] is False


def test_missing_dataset_and_cli_report_refuses_overwrite(
    tmp_path, monkeypatch, capsys
):
    missing = readiness.audit_dataset(tmp_path / "absent")
    assert missing["dataset_exists"] is False
    assert missing["blockers"] == ["dataset_directory_missing"]
    assert missing["training_ready"] is False

    root = tmp_path / "dataset"
    rows = valid_dataset(root)
    manifest = write_manifest(tmp_path / "manifest.json", valid_manifest(rows))
    output = tmp_path / "reports" / "readiness.json"
    argv = [
        "stage_readiness",
        str(root),
        "--manifest",
        str(manifest),
        "--output",
        str(output),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    readiness.main()
    assert json.loads(output.read_text(encoding="utf-8"))["training_ready"] is True
    assert json.loads(capsys.readouterr().out)["task"] == (
        "wound_healing_stage_classification"
    )
    before = output.read_bytes()
    with pytest.raises(SystemExit):
        readiness.main()
    assert output.read_bytes() == before


@pytest.mark.parametrize("extra", [None, {}, {"image_path": "../outside.png"}])
def test_complete_manifest_plus_invalid_row_blocks_training(tmp_path, extra):
    root = tmp_path / "dataset"
    rows = valid_dataset(root)
    path = write_manifest(tmp_path / "data.json", valid_manifest(rows + [extra]))
    result = readiness.audit_dataset(root, path)
    assert result["manifest"]["matched_rows"] == 15
    assert not result["manifest"]["valid"] and not result["training_ready"]
    assert "invalid_manifest_rows" in result["blockers"]


def test_private_manifest_rows_and_paths_stay_out_of_logs(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "dataset"
    rows = valid_dataset(root)
    rows[0]["patient_id"] = "private-id"
    path = write_manifest(tmp_path / "data.json", valid_manifest(rows))
    assert "private-id" not in json.dumps(readiness.audit_dataset(root, path))
    write_image(root / "Fresh" / "Healed" / "private-photo.png")
    monkeypatch.setattr(sys, "argv", ["audit", str(root), "--manifest", str(path)])
    readiness.main()
    logged = capsys.readouterr().out
    assert "private-id" not in logged and "private-photo" not in logged
    report = json.loads(logged)
    assert report["image_files"] == report["decoded_images"] == 16
    assert "ambiguous_label_paths" in report["blockers"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("patient_id", " Unknown "),
        ("patient_id", "not_available"),
        ("visit_id", "N/A"),
    ],
)
def test_placeholder_is_not_a_group(tmp_path, field, value):
    root = tmp_path / "dataset"
    rows = valid_dataset(root)
    rows[0][field] = value
    path = write_manifest(tmp_path / "data.json", valid_manifest(rows))
    result = readiness.audit_dataset(root, path)
    assert not result["training_ready"]
    assert "manifest_identity_missing" in result["blockers"]
    assert result["manifest"]["invalid_identity_rows"] == 1
