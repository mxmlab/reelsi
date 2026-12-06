#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Reelsi — macOS and Linux installation.
#
#   bash reelsi/install.sh [--cpu] [--no-optional]
#
# This script does NOT install ffmpeg or Python: they are system-level
# dependencies and pulling them silently from the internet is not appropriate.
# It tells you what is missing and how to install it.
#
# The main reason this script exists: correct torch build. A plain
# `pip install torch` on Linux with an AMD GPU installs the CPU build,
# and all GPU computation becomes orders of magnitude slower — silently,
# with no errors.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FORCE_CPU=0
NO_OPTIONAL=0
for arg in "$@"; do
  case "$arg" in
    --cpu) FORCE_CPU=1 ;;
    --no-optional) NO_OPTIONAL=1 ;;
    *) echo "unknown argument: $arg"; exit 2 ;;
  esac
done

say()  { echo "  $*"; }
step() { echo; echo "== $*"; }
bad()  { echo "  ERROR: $*" >&2; }

PY=${PYTHON:-python3}
OS="$(uname -s)"

step "Checking environment"

command -v "$PY" >/dev/null || { bad "$PY not found"; exit 1; }
PYVER="$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
say "Python $PYVER ($OS)"
[ "$PYVER" = "3.10" ] || say "WARNING: project targets 3.10; some wheels may not be available for other versions."

if [ -z "${REELSI_NO_VENV:-}" ] && "$PY" -c 'import sys; sys.exit(0 if sys.prefix == sys.base_prefix else 1)'; then
  if ! "$PY" -c "import venv, ensurepip" >/dev/null 2>&1; then
    bad "Python venv or ensurepip module is missing."
    if [ "$OS" = "Darwin" ]; then
      say "Install python3-venv or re-run with REELSI_NO_VENV=1"
    else
      say "Install: sudo apt install python3-venv  (or run with REELSI_NO_VENV=1)"
    fi
    exit 1
  fi
  say "Creating virtual environment in $HERE/.venv"
  "$PY" -m venv "$HERE/.venv"
  if [ -f "$HERE/.venv/bin/python" ]; then
    PY="$HERE/.venv/bin/python"
  else
    PY="$HERE/.venv/Scripts/python.exe"
  fi
fi

if command -v ffmpeg >/dev/null; then
  say "ffmpeg found"
else
  bad "ffmpeg not found in PATH — no audio or rendering without it."
  if [ "$OS" = "Darwin" ]; then say "Install: brew install ffmpeg"
  else say "Install: sudo apt install ffmpeg  (or your distro's package manager)"; fi
  exit 1
fi

if [ "$OS" = "Linux" ]; then
  say "NOTE: Adobe is not available on Linux — After Effects builds are not possible."
  say "Cutting and subtitles work; FCP7 XML opens in DaVinci Resolve."
fi

step "Installing torch"

if [ "$FORCE_CPU" = "1" ]; then
  say "CPU build (forced via --cpu flag)"
  "$PY" -m pip install torch==2.11.0 torchaudio==2.11.0 torchvision==0.26.0
elif [ "$OS" = "Darwin" ]; then
  # On Apple Silicon the default PyPI wheel already includes Metal (MPS) —
  # no separate index needed, unlike CUDA and ROCm.
  say "macOS — default build, MPS (Metal) is included"
  "$PY" -m pip install torch==2.11.0 torchaudio==2.11.0 torchvision==0.26.0
elif command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then
  say "NVIDIA detected — installing CUDA 12.6 build (torch 2.11.0 pair, see requirements.txt)"
  "$PY" -m pip install torch==2.11.0 torchaudio==2.11.0 torchvision==0.26.0 \
      --index-url https://download.pytorch.org/whl/cu126
elif command -v rocminfo >/dev/null 2>&1 || [ -d /opt/rocm ]; then
  say "ROCm detected — installing AMD build"
  say "If your ROCm version differs, install torch manually: https://pytorch.org/get-started/locally/"
  "$PY" -m pip install torch==2.11.0 torchaudio==2.11.0 torchvision==0.26.0 \
      --index-url https://download.pytorch.org/whl/rocm7.1
else
  say "GPU not detected — CPU build. Everything will work, but orders of magnitude slower."
  "$PY" -m pip install torch==2.11.0 torchaudio==2.11.0 torchvision==0.26.0
fi

step "Installing dependencies"
"$PY" -m pip install -r "$HERE/requirements.txt" -c "$HERE/constraints.txt"

if [ "$NO_OPTIONAL" = "0" ]; then
  step "Optional dependencies (skip with --no-optional)"
  say "Each one disables a single feature; errors here are not fatal."
  # set +e intentionally: gigaam pulls from git and fails where git is not installed.
  # That is not a reason to abort installation.
  set +e
  "$PY" -m pip install -r "$HERE/requirements-optional.txt" -c "$HERE/constraints.txt"
  set -e
fi

step "Модели автозвука"
# Скачиваем заранее (~2 ГБ), а не посреди первой работы. Сбой — предупреждение, установка не падает.
say "Скачиваю модели автозвука (~2 ГБ)…"
(cd "$HERE" && "$PY" -m core.voice_auto --prefetch) || say "ВНИМАНИЕ: модели автозвука не скачались — докачаются при первом браке или при запуске сервера."
# onnxruntime (FireRedVAD) ставим, только если не импортируется ни он, ни onnxruntime-gpu: два пакета
# в одном окружении конфликтуют (core/ort_gpu.py).
if ! "$PY" -c "import onnxruntime" >/dev/null 2>&1; then
    say "Ставлю onnxruntime (FireRedVAD)…"
    "$PY" -m pip install onnxruntime -c "$HERE/constraints.txt" || say "ВНИМАНИЕ: onnxruntime не поставился — ступень «Голос» нарезки не запустится."
fi
# FireRedVAD (детектор речи ступени «Голос»): веса 2.4 МБ, сбой — предупреждение, установка не падает.
say "Скачиваю веса FireRedVAD (2.4 МБ)…"
(cd "$HERE" && "$PY" -m core.frvad --prefetch) || say "ВНИМАНИЕ: веса FireRedVAD не скачались — скачаются при первой нарезке."

step "Verification"
# A failed check must not abort the installation, but staying silent about it is
# worse: keep the exit code and say it out loud (installer still succeeds).
DOCTOR_RC=0
BOOTSTRAP_RC=0
"$PY" "$HERE/doctor.py" || DOCTOR_RC=$?
# bootstrap переехал в пакет core/: из корня он запускается как модуль, а не по пути
# к файлу — иначе `core.paths` не найдётся и личные файлы заведутся не там.
(cd "$HERE" && "$PY" -m core.bootstrap) || BOOTSTRAP_RC=$?
if [ "$DOCTOR_RC" -ne 0 ] || [ "$BOOTSTRAP_RC" -ne 0 ]; then
  echo
  say "WARNING: the environment check found problems — see above."
  say "Reelsi is installed, but fix them before the first run."
fi

echo
echo "Run:  \"$PY\" \"$HERE/webui.py\""
