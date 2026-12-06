# SPDX-License-Identifier: AGPL-3.0-or-later
# Reelsi - Windows installation.
#
#   powershell -ExecutionPolicy Bypass -File reelsi\install.ps1
#
# This script does NOT install ffmpeg or Python: they are system-level
# dependencies and pulling them silently from the internet is not appropriate.
# It tells you what is missing and how to install it.
#
# The main reason this script exists: correct torch build. If you install torch
# with a plain `pip install torch`, you get the CPU build, and all GPU
# computation becomes orders of magnitude slower - silently, with no errors.

param(
    [switch]$Cpu,          # force CPU torch build (skip GPU detection)
    [switch]$NoOptional    # skip optional dependencies
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Say($msg)  { Write-Host "  $msg" }
function Step($msg) { Write-Host "`n== $msg" -ForegroundColor Cyan }
function Bad($msg)  { Write-Host "  ERROR: $msg" -ForegroundColor Red }

function Resolve-Python {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        try {
            $exe = (& py -3.10 -c "import sys; print(sys.executable)" 2>$null)
            if ($LASTEXITCODE -eq 0 -and $exe -and $exe.Trim() -ne "") {
                return $exe.Trim()
            }
        } catch {
        }
    }

    if (Get-Command python -ErrorAction SilentlyContinue) {
        try {
            $exe = (& python -c "import sys; print(sys.executable) if sys.version_info[:2] == (3, 10) else sys.exit(1)" 2>$null)
            if ($LASTEXITCODE -eq 0 -and $exe -and $exe.Trim() -ne "") {
                return $exe.Trim()
            }
        } catch {
        }
    }

    throw "Python 3.10 not found. Install it: winget install Python.Python.3.10 - and if it is already installed, make sure it is registered with the py launcher."
}

Step "Checking environment"

try {
    $py = Resolve-Python
} catch {
    Bad $_.Exception.Message
    exit 1
}
Say "Python 3.10: $py"

if (-not $env:REELSI_NO_VENV) {
    $inVenv = $false
    try {
        & $py -c "import sys; sys.exit(0 if sys.prefix != sys.base_prefix else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) { $inVenv = $true }
    } catch {
    }
    if (-not $inVenv) {
        $venvOk = $false
        try {
            & $py -c "import venv, ensurepip" 2>$null
            if ($LASTEXITCODE -eq 0) { $venvOk = $true }
        } catch {
        }
        if (-not $venvOk) {
            Bad "Python venv or ensurepip module is missing. Install Python with venv support or run with `$env:REELSI_NO_VENV=1"
            exit 1
        }
        $venvDir = Join-Path $here ".venv"
        Say "Creating virtual environment in $venvDir"
        & $py -m venv $venvDir
        $venvPy = Join-Path $venvDir "Scripts\python.exe"
        if (-not (Test-Path $venvPy)) {
            $venvPy = Join-Path $venvDir "bin\python.exe"
        }
        if (Test-Path $venvPy) {
            $py = $venvPy
        }
    }
}

if (Get-Command ffmpeg -ErrorAction SilentlyContinue) {
    Say "ffmpeg found"
} else {
    Bad "ffmpeg not found in PATH - no audio or rendering without it."
    Say "Install: winget install Gyan.FFmpeg  (then open a new terminal window)"
    exit 1
}

Step "Installing torch"

# GPU detection via nvidia-smi: the only reliable indicator before torch
# is installed.
$cuda = $false
if (-not $Cpu) {
    if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
        try { nvidia-smi | Out-Null; $cuda = $true } catch { $cuda = $false }
    }
}

if ($cuda) {
    Say "NVIDIA detected - installing CUDA 12.6 build (torch 2.11.0 pair, see requirements.txt)"
    & $py -m pip install torch==2.11.0 torchaudio==2.11.0 torchvision==0.26.0 `
        --index-url https://download.pytorch.org/whl/cu126
} else {
    if ($Cpu) { Say "CPU build (forced via -Cpu flag)" }
    else {
        Say "NVIDIA not detected - installing CPU build."
        Say "If you have an AMD GPU: there is a separate ROCm build, see docs/PLATFORMS.md"
    }
    & $py -m pip install torch==2.11.0 torchaudio==2.11.0 torchvision==0.26.0
}

Step "Installing dependencies"
& $py -m pip install -r (Join-Path $here "requirements.txt") -c (Join-Path $here "constraints.txt")

if (-not $NoOptional) {
    Step "Optional dependencies (skip with -NoOptional)"
    Say "Each one disables a single feature; errors here are not fatal."
    # Intentionally without -ErrorAction Stop: gigaam pulls from git and fails
    # for users without git in PATH. That is not a reason to abort installation.
    $ErrorActionPreference = "Continue"
    & $py -m pip install -r (Join-Path $here "requirements-optional.txt") -c (Join-Path $here "constraints.txt")
    $ErrorActionPreference = "Stop"
}

Step "Модели автозвука"
# Скачиваем заранее (~2 ГБ), а не посреди первой работы. Сбой — предупреждение, установка не падает.
Say "Скачиваю модели автозвука (~2 ГБ)…"
Push-Location $here
try { & $py -m core.voice_auto --prefetch } finally { Pop-Location }
if ($LASTEXITCODE -ne 0) {
    Write-Host "  ВНИМАНИЕ: модели автозвука не скачались — докачаются при первом браке или при запуске сервера." -ForegroundColor Yellow
}
# onnxruntime (FireRedVAD) ставим, только если не импортируется ни он, ни onnxruntime-gpu: два пакета
# в одном окружении конфликтуют (core/ort_gpu.py). Stderr не глушим: при [Stop] он стал бы ошибкой.
& $py -c "import onnxruntime" | Out-Null
if ($LASTEXITCODE -ne 0) {
    Say "Ставлю onnxruntime (FireRedVAD)…"
    & $py -m pip install onnxruntime -c (Join-Path $here "constraints.txt")
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  ВНИМАНИЕ: onnxruntime не поставился — ступень «Голос» нарезки не запустится." -ForegroundColor Yellow
    }
}
# FireRedVAD (детектор речи ступени «Голос»): веса 2.4 МБ, сбой — предупреждение, установка не падает.
Say "Скачиваю веса FireRedVAD (2.4 МБ)…"
Push-Location $here
try { & $py -m core.frvad --prefetch } finally { Pop-Location }
if ($LASTEXITCODE -ne 0) {
    Write-Host "  ВНИМАНИЕ: веса FireRedVAD не скачались — скачаются при первой нарезке." -ForegroundColor Yellow
}

Step "Verification"
# Упавшая проверка не должна валить установку, но и молчать о ней нельзя: код
# возврата сохраняем и говорим вслух (установка по-прежнему завершается успехом).
& $py (Join-Path $here "doctor.py")
$doctorRc = $LASTEXITCODE
# bootstrap переехал в пакет core/: из корня он запускается как модуль, а не по пути
# к файлу — иначе `core.paths` не найдётся и личные файлы заведутся не там.
Push-Location $here
try { & $py -m core.bootstrap } finally { Pop-Location }
$bootstrapRc = $LASTEXITCODE

if ($doctorRc -ne 0 -or $bootstrapRc -ne 0) {
    Write-Host "`n  WARNING: the environment check found problems — see above." -ForegroundColor Yellow
    Write-Host "  Reelsi is installed, but fix them before the first run." -ForegroundColor Yellow
}

Write-Host "`nRun:  & `"$py`" reelsi\webui.py" -ForegroundColor Green
