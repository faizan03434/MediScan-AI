"""Error types for the proposal-aligned five-class training pipeline."""
from __future__ import annotations


class ProposalFiveClassError(RuntimeError):
    """Base error for this isolated training package."""


class ConfigurationError(ProposalFiveClassError):
    """Invalid CLI/configuration values."""


class DatasetError(ProposalFiveClassError):
    """Invalid split CSV schema, labels, paths, or unreadable images."""


class ProvenanceError(ProposalFiveClassError):
    """Split provenance files are missing, invalid, or inconsistent."""


class ModelError(ProposalFiveClassError):
    """Model construction or pretrained-weight resolution failed."""


class TrainingError(ProposalFiveClassError):
    """Training-loop failure."""


class CheckpointError(TrainingError):
    """Safe checkpoint loading or model-checkpoint validation failure."""
