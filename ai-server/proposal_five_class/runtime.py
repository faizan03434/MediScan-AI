"""Runtime helpers for deterministic training and environment capture."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import platform
import random
import sys
from pathlib import Path
from typing import Any

import numpy as np
import torch
from PIL import Image

from . import config as cfg
from .errors import TrainingError


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def utc_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%SZ")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json_atomic(path: Path, payload: Any) -> None:
    """Write UTF-8 strict JSON atomically; rejects NaN/Infinity."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def resolve_device(requested: str) -> torch.device:
    if requested == "cpu":
        return torch.device("cpu")
    if requested == "cuda":
        if not torch.cuda.is_available():
            raise TrainingError(
                "CUDA was requested but torch.cuda.is_available() is False in this environment."
            )
        return torch.device("cuda")
    if requested == "auto":
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    raise TrainingError(f"Unsupported device request: {requested!r}")


def seed_everything(seed: int) -> dict[str, Any]:
    """Seed Python, NumPy and PyTorch and enable practical deterministic settings."""
    os.environ.setdefault("PYTHONHASHSEED", str(seed))
    os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed(seed)
        torch.cuda.manual_seed_all(seed)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False
    deterministic_enabled = False
    deterministic_warn_only = None
    try:
        torch.use_deterministic_algorithms(True, warn_only=True)
        deterministic_enabled = True
        deterministic_warn_only = True
    except (AttributeError, TypeError):
        try:
            torch.use_deterministic_algorithms(True)
            deterministic_enabled = True
            deterministic_warn_only = False
        except Exception:
            deterministic_enabled = False
    return {
        "seed": seed,
        "python_random_seeded": True,
        "numpy_seeded": True,
        "torch_cpu_seeded": True,
        "torch_cuda_seeded": bool(torch.cuda.is_available()),
        "cudnn_deterministic": bool(torch.backends.cudnn.deterministic),
        "cudnn_benchmark": bool(torch.backends.cudnn.benchmark),
        "torch_use_deterministic_algorithms": deterministic_enabled,
        "torch_deterministic_warn_only": deterministic_warn_only,
        "cublas_workspace_config": os.environ.get("CUBLAS_WORKSPACE_CONFIG"),
        "notes": (
            "Deterministic settings are enabled where practical. Cross-device exact "
            "bitwise reproducibility is not guaranteed, especially with CUDA kernels."
        ),
    }


def seed_worker(worker_id: int) -> None:
    """Seed worker Python/NumPy RNGs from PyTorch's deterministic worker seed."""
    del worker_id
    worker_seed = torch.initial_seed() % (2**32)
    np.random.seed(worker_seed)
    random.seed(worker_seed)


def collect_environment(
    device: torch.device,
    seed_settings: dict[str, Any],
) -> dict[str, Any]:
    import sklearn
    import torchvision

    cuda_available = bool(torch.cuda.is_available())
    hardware: dict[str, Any] = {
        "device": str(device),
        "device_type": device.type,
        "cuda_available": cuda_available,
        "cuda_device_count": int(torch.cuda.device_count()) if cuda_available else 0,
        "cuda_version": torch.version.cuda,
        "cudnn_version": torch.backends.cudnn.version() if cuda_available else None,
        "cpu_count": os.cpu_count(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
    }
    if device.type == "cuda" and cuda_available:
        index = device.index if device.index is not None else torch.cuda.current_device()
        props = torch.cuda.get_device_properties(index)
        hardware["cuda_device_name"] = props.name
        hardware["cuda_device_total_memory_bytes"] = int(props.total_memory)
        hardware["cuda_compute_capability"] = f"{props.major}.{props.minor}"
    else:
        hardware["cuda_device_name"] = None
        hardware["cuda_device_total_memory_bytes"] = None
        hardware["cuda_compute_capability"] = None

    return {
        "captured_utc": utc_now(),
        "package_version": cfg.PACKAGE_VERSION,
        "python": {
            "version": sys.version.split()[0],
            "implementation": platform.python_implementation(),
            "executable": sys.executable,
        },
        "packages": {
            "torch": torch.__version__,
            "torchvision": torchvision.__version__,
            "numpy": np.__version__,
            "pillow": Image.__version__,
            "scikit_learn": sklearn.__version__,
        },
        "hardware": hardware,
        "determinism": seed_settings,
        "label_status": cfg.DEFAULT_LABEL_STATUS,
        "provisional": True,
        "caveats": list(cfg.CAVEATS),
    }
