#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "==> Installing Linux runtime libraries for OpenCV and MediaPipe..."
sudo apt-get update
sudo apt-get install -y --no-install-recommends \
  libgl1 \
  libglib2.0-0 \
  libgomp1 \
  libsm6 \
  libxext6 \
  libxrender1
sudo rm -rf /var/lib/apt/lists/*

PYTHON_BIN="$(command -v python3.11 || command -v python3)"
echo "==> Creating ai-server/.venv using $($PYTHON_BIN --version)..."
"$PYTHON_BIN" -m venv ai-server/.venv

ai-server/.venv/bin/python -m pip install --no-cache-dir --upgrade pip
ai-server/.venv/bin/python -m pip install --no-cache-dir \
  torch==2.4.1 torchvision==0.19.1 \
  --index-url https://download.pytorch.org/whl/cpu
ai-server/.venv/bin/python -m pip install --no-cache-dir \
  -r ai-server/requirements.txt \
  -r ai-server/requirements-research.txt

echo "==> Restoring .NET solution (backend/MediScan.sln)..."
dotnet restore backend/MediScan.sln

echo "==> Installing Admin Web dependencies (apps/web-admin)..."
(cd apps/web-admin && npm ci)

echo "==> Codespace post-create setup complete."
