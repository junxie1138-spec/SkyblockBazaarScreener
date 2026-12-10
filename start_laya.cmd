@echo off
setlocal
cd /d "%~dp0"

set "LAYA_HOST=127.0.0.1"
set "LAYA_PORT=8000"
set "LAYA_DEVICE=cuda"
set "LAYA_PRELOAD=1"
set "LAYA_MODELS=typed-decisions"
set "LAYA_DEFAULT_MODEL=typed-decisions"
set "LAYA_MAX_LOADED=1"
set "LAYA_IDLE_UNLOAD_SECONDS=0"
set "LAYA_VEGA_DEFAULT=0"
if not defined HF_HOME set "HF_HOME=%~dp0models\huggingface"

if not exist ".venv-laya\Scripts\laya-serve.exe" (
    echo Laya is not installed in .venv-laya.
    echo Run: python -m venv .venv-laya
    echo Then: .venv-laya\Scripts\python.exe -m pip install -r requirements-laya.txt
    exit /b 1
)

".venv-laya\Scripts\python.exe" -c "import torch; raise SystemExit(0 if torch.cuda.is_available() else 1)" >nul 2>&1
if errorlevel 1 (
    echo CUDA unavailable; using CPU.
    set "LAYA_DEVICE=cpu"
)

".venv-laya\Scripts\laya-serve.exe"
