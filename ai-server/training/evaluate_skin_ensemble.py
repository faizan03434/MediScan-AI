import argparse
import json
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F
from sklearn.metrics import balanced_accuracy_score, f1_score, precision_score

try:
    from train_skin_v4_twostage import (
        build_eval_report,
        compute_ece,
        evaluate_selective_abstention,
        fit_temperature,
        print_eval_summary,
        tune_logit_adjustment_tau,
    )
except ImportError:
    from training.train_skin_v4_twostage import (
        build_eval_report,
        compute_ece,
        evaluate_selective_abstention,
        fit_temperature,
        print_eval_summary,
        tune_logit_adjustment_tau,
    )


def load_logit_artifact(path: Path, expected_split: str) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"Missing logit artifact: {path}")
    payload = torch.load(path, map_location="cpu", weights_only=True)
    required = {"split", "taxonomy", "classes", "arch", "logits", "truth", "sha256", "log_prior"}
    missing = required - set(payload.keys())
    if missing:
        raise ValueError(f"Logit artifact {path} missing required keys: {sorted(missing)}")
    if payload["split"] != expected_split:
        raise ValueError(f"Expected split {expected_split!r} in {path}, got {payload['split']!r}")
    logits = payload["logits"].detach().cpu().float()
    if logits.ndim != 2:
        raise ValueError(f"Expected 2D logits tensor in {path}, got shape {tuple(logits.shape)}")
    if logits.shape[0] != len(payload["truth"]) or logits.shape[0] != len(payload["sha256"]):
        raise ValueError(f"Row count mismatch between logits, truth, and sha256 in {path}")
    if logits.shape[1] != len(payload["classes"]) or logits.shape[1] != len(payload["log_prior"]):
        raise ValueError(f"Class count mismatch between logits, classes, and log_prior in {path}")
    payload["logits"] = logits
    return payload


def normalize_ensemble_weights(num_models: int, weights: list[float] | None) -> list[float]:
    if num_models < 2:
        raise ValueError(f"Ensemble requires at least 2 model directories, got {num_models}")
    if weights is None:
        return [1.0 / num_models] * num_models
    if len(weights) != num_models:
        raise ValueError(f"--weights length ({len(weights)}) must match --model-dirs length ({num_models})")
    if any(not np.isfinite(w) or w <= 0.0 for w in weights):
        raise ValueError(f"All ensemble weights must be finite and > 0, got {weights}")
    total = float(sum(weights))
    return [float(w) / total for w in weights]


def verify_ensemble_alignment(val_items: list[dict], test_items: list[dict]) -> tuple[str, list[str], torch.Tensor]:
    ref_val = val_items[0]
    ref_test = test_items[0]
    taxonomy = str(ref_val["taxonomy"])
    classes = [str(c) for c in ref_val["classes"]]
    ref_log_prior = np.asarray(ref_val["log_prior"], dtype=np.float64)

    if str(ref_test["taxonomy"]) != taxonomy or [str(c) for c in ref_test["classes"]] != classes:
        raise ValueError("Taxonomy or class list mismatch between val_logits.pt and test_logits.pt")
    if not np.allclose(ref_log_prior, np.asarray(ref_test["log_prior"], dtype=np.float64), atol=1e-5):
        raise ValueError("log_prior mismatch between val_logits.pt and test_logits.pt")

    for idx, (v_item, t_item) in enumerate(zip(val_items[1:], test_items[1:]), start=1):
        if str(v_item["taxonomy"]) != taxonomy or str(t_item["taxonomy"]) != taxonomy:
            raise ValueError(f"Model {idx} taxonomy mismatch: expected {taxonomy!r}")
        if [str(c) for c in v_item["classes"]] != classes or [str(c) for c in t_item["classes"]] != classes:
            raise ValueError(f"Model {idx} class list mismatch: expected {classes}")
        if v_item["truth"] != ref_val["truth"]:
            raise ValueError(f"Model {idx} val ground-truth labels do not match model 0")
        if t_item["truth"] != ref_test["truth"]:
            raise ValueError(f"Model {idx} test ground-truth labels do not match model 0")
        if v_item["sha256"] != ref_val["sha256"]:
            raise ValueError(f"Model {idx} val sample sha256 ordering does not match model 0")
        if t_item["sha256"] != ref_test["sha256"]:
            raise ValueError(f"Model {idx} test sample sha256 ordering does not match model 0")
        if not np.allclose(ref_log_prior, np.asarray(v_item["log_prior"], dtype=np.float64), atol=1e-5):
            raise ValueError(f"Model {idx} val log_prior does not match model 0")
        if not np.allclose(ref_log_prior, np.asarray(t_item["log_prior"], dtype=np.float64), atol=1e-5):
            raise ValueError(f"Model {idx} test log_prior does not match model 0")

    return taxonomy, classes, torch.tensor(ref_log_prior, dtype=torch.float32)


def _eval_bias_metrics(
    val_logits_np: np.ndarray,
    val_truth_np: np.ndarray,
    bias: np.ndarray,
    num_classes: int,
) -> tuple[float, float, np.ndarray, np.ndarray]:
    preds = np.argmax(val_logits_np + bias[None, :], axis=1)
    bal_acc = float(balanced_accuracy_score(val_truth_np, preds))
    macro_f1 = float(f1_score(val_truth_np, preds, labels=list(range(num_classes)), average="macro", zero_division=0))
    precs = precision_score(val_truth_np, preds, labels=list(range(num_classes)), average=None, zero_division=0)
    pred_counts = np.bincount(preds, minlength=num_classes)
    return bal_acc, macro_f1, precs, pred_counts


def tune_class_logit_bias(
    val_logits: torch.Tensor,
    val_truth: list[int],
    num_classes: int,
    bound: float = 1.5,
    min_precision: float = 0.25,
) -> tuple[torch.Tensor, dict]:
    if bound <= 0.0:
        raise ValueError(f"--bias-bound must be > 0, got {bound}")
    if not 0.0 <= min_precision <= 1.0:
        raise ValueError(f"--bias-min-precision must be in [0.0, 1.0], got {min_precision}")

    logits_np = val_logits.detach().cpu().float().numpy()
    truth_np = np.asarray(val_truth, dtype=np.int64)
    bias = np.zeros(num_classes, dtype=np.float64)

    base_bal, base_f1, base_precs, _ = _eval_bias_metrics(logits_np, truth_np, bias, num_classes)
    class_floors = np.minimum(min_precision, base_precs)

    best_bal = base_bal
    best_f1 = base_f1
    best_norm = 0.0

    def is_feasible(precs: np.ndarray, pred_counts: np.ndarray) -> bool:
        for c in range(num_classes):
            if pred_counts[c] > 0 and precs[c] + 1e-12 < class_floors[c]:
                return False
        return True

    def is_better(cand_bal: float, cand_f1: float, cand_norm: float) -> bool:
        if cand_bal > best_bal + 1e-9:
            return True
        if abs(cand_bal - best_bal) <= 1e-9:
            if cand_f1 > best_f1 + 1e-9:
                return True
            if abs(cand_f1 - best_f1) <= 1e-9 and cand_norm < best_norm - 1e-9:
                return True
        return False

    coarse_grid = np.round(np.arange(-bound, bound + 1e-9, 0.25), 6)
    for pass_idx in range(3):
        for c in range(num_classes):
            if pass_idx == 0:
                candidates = coarse_grid
            else:
                low = max(-bound, float(bias[c]) - 0.30)
                high = min(bound, float(bias[c]) + 0.30)
                candidates = np.round(np.arange(low, high + 1e-9, 0.05), 6)
            for val in candidates:
                cand = bias.copy()
                cand[c] = float(np.clip(val, -bound, bound))
                cand_bal, cand_f1, cand_precs, cand_counts = _eval_bias_metrics(logits_np, truth_np, cand, num_classes)
                if not is_feasible(cand_precs, cand_counts):
                    continue
                cand_norm = float(np.linalg.norm(cand))
                if is_better(cand_bal, cand_f1, cand_norm):
                    bias = cand
                    best_bal = cand_bal
                    best_f1 = cand_f1
                    best_norm = cand_norm

    centered = np.clip(bias - float(np.mean(bias)), -bound, bound)
    cen_bal, cen_f1, cen_precs, cen_counts = _eval_bias_metrics(logits_np, truth_np, centered, num_classes)
    if is_feasible(cen_precs, cen_counts) and cen_bal + 1e-9 >= best_bal:
        bias = centered
        best_bal = cen_bal

    meta = {
        "enabled": True,
        "bound": float(bound),
        "min_precision": float(min_precision),
        "val_balanced_accuracy_before": float(base_bal),
        "val_balanced_accuracy_after": float(best_bal),
    }
    return torch.tensor(bias, dtype=torch.float32), meta


def evaluate_ensemble(
    model_dirs: list[Path],
    output_dir: Path,
    weights: list[float] | None = None,
    abstain_threshold: float = 0.55,
    tune_class_bias: bool = False,
    bias_bound: float = 1.5,
    bias_min_precision: float = 0.25,
    force: bool = False,
) -> dict:
    if not 0.0 <= abstain_threshold <= 1.0:
        raise ValueError("--abstain-threshold must be in [0.0, 1.0]")
    card_path = output_dir / "ensemble_model_card.json"
    if card_path.exists() and not force:
        raise FileExistsError(f"{card_path} already exists; pass --force to overwrite")

    norm_weights = normalize_ensemble_weights(len(model_dirs), weights)
    val_items = [load_logit_artifact(d / "val_logits.pt", "val") for d in model_dirs]
    test_items = [load_logit_artifact(d / "test_logits.pt", "test") for d in model_dirs]

    taxonomy, classes, log_prior = verify_ensemble_alignment(val_items, test_items)
    val_truth = list(val_items[0]["truth"])
    test_truth = list(test_items[0]["truth"])

    member_summaries: list[dict] = []
    ens_val_logits = torch.zeros_like(val_items[0]["logits"])
    ens_test_logits = torch.zeros_like(test_items[0]["logits"])

    for model_dir, w, v_item, t_item in zip(model_dirs, norm_weights, val_items, test_items):
        member_temp, member_val_nll_before, member_val_nll_after = fit_temperature(v_item["logits"], val_truth)
        norm_val_logits = v_item["logits"] / member_temp
        norm_test_logits = t_item["logits"] / member_temp
        ens_val_logits = ens_val_logits + w * norm_val_logits
        ens_test_logits = ens_test_logits + w * norm_test_logits

        member_test_report = build_eval_report(test_truth, norm_test_logits.argmax(dim=1).tolist(), classes)
        member_summaries.append({
            "model_dir": str(model_dir),
            "arch": str(v_item["arch"]),
            "weight": float(w),
            "member_temperature": float(member_temp),
            "val_nll_before": float(member_val_nll_before),
            "val_nll_after": float(member_val_nll_after),
            "test_balanced_accuracy": member_test_report["balanced_accuracy"],
            "test_ordinary_accuracy": member_test_report["ordinary_accuracy"],
        })

    tau_grid = (0.0, 0.25, 0.5, 0.75, 1.0)
    if tune_class_bias:
        adjustment_mode = "class_logit_bias"
        best_tau = 0.0
        tau_sweep: list[dict] = []
        bias_tensor, bias_meta = tune_class_logit_bias(
            ens_val_logits,
            val_truth,
            num_classes=len(classes),
            bound=bias_bound,
            min_precision=bias_min_precision,
        )
        ens_val_logits_adj = ens_val_logits + bias_tensor
        ens_test_logits_adj = ens_test_logits + bias_tensor
        class_bias_info = {
            **bias_meta,
            "offsets": {cls: float(bias_tensor[i].item()) for i, cls in enumerate(classes)},
        }
    else:
        adjustment_mode = "scalar_tau"
        best_tau, tau_sweep = tune_logit_adjustment_tau(val_truth, ens_val_logits, log_prior, tau_grid=tau_grid)
        ens_val_logits_adj = ens_val_logits - best_tau * log_prior
        ens_test_logits_adj = ens_test_logits - best_tau * log_prior
        class_bias_info = {
            "enabled": False,
            "bound": float(bias_bound),
            "min_precision": float(bias_min_precision),
            "offsets": {cls: 0.0 for cls in classes},
        }

    ens_temp, val_nll_before, val_nll_after = fit_temperature(ens_val_logits_adj, val_truth)
    val_ece_before = compute_ece(F.softmax(ens_val_logits_adj, dim=1), val_truth, n_bins=10)
    val_ece_after = compute_ece(F.softmax(ens_val_logits_adj / ens_temp, dim=1), val_truth, n_bins=10)

    test_probs_before = F.softmax(ens_test_logits_adj, dim=1)
    test_probs_after = F.softmax(ens_test_logits_adj / ens_temp, dim=1)
    test_ece_before = compute_ece(test_probs_before, test_truth, n_bins=10)
    test_ece_after = compute_ece(test_probs_after, test_truth, n_bins=10)

    val_raw_report = build_eval_report(val_truth, ens_val_logits.argmax(dim=1).tolist(), classes)
    val_adj_report = build_eval_report(val_truth, ens_val_logits_adj.argmax(dim=1).tolist(), classes)
    test_raw_report = build_eval_report(test_truth, ens_test_logits.argmax(dim=1).tolist(), classes)
    test_adj_report = build_eval_report(test_truth, ens_test_logits_adj.argmax(dim=1).tolist(), classes)
    test_abstention = evaluate_selective_abstention(test_probs_after, test_truth, classes, threshold=abstain_threshold)

    card = {
        "model_family": "skindisnet-v4-calibrated-ensemble",
        "taxonomy": taxonomy,
        "classes": classes,
        "adjustment_mode": adjustment_mode,
        "clinical_approved": False,
        "commercial_release_allowed": False,
        "val_count": len(val_truth),
        "test_count": len(test_truth),
        "members": member_summaries,
        "logit_adjustment": {
            "tau_grid": list(tau_grid),
            "selected_tau": float(best_tau),
            "val_sweep": tau_sweep,
        },
        "class_logit_bias": class_bias_info,
        "calibration": {
            "fitted_on_split": "val",
            "per_model_temperature_normalized": True,
            "calibration_temperature": float(ens_temp),
            "val_nll_before": float(val_nll_before),
            "val_nll_after": float(val_nll_after),
            "val_ece_before": float(val_ece_before),
            "val_ece_after": float(val_ece_after),
            "test_ece_before": float(test_ece_before),
            "test_ece_after": float(test_ece_after),
            "n_bins": 10,
        },
        "selective_abstention": test_abstention,
        "validation_reports": {
            "raw": val_raw_report,
            "logit_adjusted": val_adj_report,
        },
        "held_out_test_reports": {
            "raw": test_raw_report,
            "logit_adjusted": test_adj_report,
        },
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    return card


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Calibrated multi-backbone ensemble evaluator consuming Stage 2 val_logits.pt and test_logits.pt"
    )
    parser.add_argument("--model-dirs", type=Path, nargs="+", required=True)
    parser.add_argument("--weights", type=float, nargs="+", default=None)
    parser.add_argument("--abstain-threshold", type=float, default=0.55)
    parser.add_argument("--tune-class-bias", action="store_true", default=False)
    parser.add_argument("--bias-bound", type=float, default=1.5)
    parser.add_argument("--bias-min-precision", type=float, default=0.25)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    card = evaluate_ensemble(
        model_dirs=args.model_dirs,
        output_dir=args.output,
        weights=args.weights,
        abstain_threshold=args.abstain_threshold,
        tune_class_bias=args.tune_class_bias,
        bias_bound=args.bias_bound,
        bias_min_precision=args.bias_min_precision,
        force=args.force,
    )
    classes = card["classes"]
    cal = card["calibration"]
    abstain = card["selective_abstention"]
    tau = card["logit_adjustment"]["selected_tau"]
    adj_label = (
        f"Class-Bias Tuned {card['class_logit_bias']['offsets']}"
        if card["adjustment_mode"] == "class_logit_bias"
        else f"Logit-Adjusted tau={tau:.2f}"
    )

    print_eval_summary(f"ENSEMBLE HELD-OUT TEST ({card['taxonomy']}, Raw)", classes, card["held_out_test_reports"]["raw"])
    print_eval_summary(
        f"ENSEMBLE HELD-OUT TEST ({card['taxonomy']}, {adj_label})",
        classes,
        card["held_out_test_reports"]["logit_adjusted"],
    )
    sel_acc_str = f"{abstain['selective_accuracy'] * 100:.2f}%" if abstain["selective_accuracy"] is not None else "N/A"
    print(
        f"Ensemble Calibration (Val-fitted T_ens={cal['calibration_temperature']:.4f}) | "
        f"Val NLL: {cal['val_nll_before']:.4f} -> {cal['val_nll_after']:.4f} | "
        f"Val ECE: {cal['val_ece_before']:.4f} -> {cal['val_ece_after']:.4f} | "
        f"Test ECE: {cal['test_ece_before']:.4f} -> {cal['test_ece_after']:.4f} | "
        f"Abstain@{args.abstain_threshold:.2f}: coverage={abstain['coverage'] * 100:.2f}% "
        f"({abstain['accepted_count']}/{abstain['total']}), selective_acc={sel_acc_str}",
        flush=True,
    )
    print(f"Saved ensemble_model_card.json to {args.output}", flush=True)


if __name__ == "__main__":
    main()
