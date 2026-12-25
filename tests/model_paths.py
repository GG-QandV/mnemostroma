# SPDX-License-Identifier: FSL-1.1-MIT
"""Where tests look for real ONNX models.

Same places the application resolves them from: the installed
~/.mnemostroma/models, else <repo>/models. Without either, model tests are skipped.
"""
from pathlib import Path


def _models_dir() -> Path:
    installed = Path.home() / ".mnemostroma" / "models"
    if installed.is_dir():
        return installed
    return Path(__file__).resolve().parents[1] / "models"


MODELS_DIR = _models_dir()
