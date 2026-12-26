# Model Card Template (Research Only)

Use this template for any research model artifact/report. Do not publish private data, patient identifiers, secrets, or checkpoint files.

## Model summary

- **Model name:**
- **Version/date:**
- **Module:** (skin / anaemia / wound / other)
- **Task formulation:** (e.g., single-label classification, multi-label weighted differential, segmentation)
- **Intended use:** Research evaluation only
- **Not intended for:** Clinical diagnosis, treatment decisions, production deployment

## Governance

- `clinical_approved`: false
- `legal_approved`: false
- `privacy_approved`: false
- `training_authorized`: false

## Data

- **Dataset(s):** (public name/source; no private paths)
- **Split strategy:** (patient-level / image-level / other; describe leakage controls)
- **Known data limitations:** (imbalance, label noise, missing demographics, etc.)
- **Sensitive data statement:** No raw images, restricted manifests, or patient identifiers included in this card.

## Training

- **Architecture:**
- **Input/preprocessing:**
- **Training environment:** (hardware/OS/framework versions)
- **Hyperparameters:** (epochs, batch size, lr, loss, seed)
- **Checkpoint location:** local/private (do not commit)

## Evaluation

- **Primary metric(s):** (e.g., macro mAP, AP per label, Dice; define clearly)
- **Important metric note:** Average Precision (AP/mAP) is not classification accuracy.
- **Results:** (summary table)
- **Calibration/thresholding:** (if applicable)
- **Failure cases / error analysis:**

## Limitations and risks

- Dataset bias / representativeness limits
- No external clinical validation (unless explicitly documented)
- Potential harmful false positives/false negatives
- Not safe for clinical use

## Ethical and privacy considerations

- Consent/data permissions status
- De-identification/redaction status
- Restrictions on sharing

## Reproducibility notes

- Command(s) used:
- Config/seed:
- Evaluation script/report path:
