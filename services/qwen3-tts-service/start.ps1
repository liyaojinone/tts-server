$ErrorActionPreference = "Stop"

$serviceRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$workspaceRoot = Split-Path -Parent (Split-Path -Parent $serviceRoot)
$defaultPython = Join-Path $workspaceRoot "runtime\python\cp311\python.exe"
$portableLauncher = Join-Path $workspaceRoot "runtime\portable_python_launcher.py"
$servicePackages = Join-Path $serviceRoot ".venv\Lib\site-packages"
$usePortableRuntime = -not [bool]$env:QWEN3_TTS_PYTHON
$pythonExe = if ($env:QWEN3_TTS_PYTHON) { $env:QWEN3_TTS_PYTHON } else { $defaultPython }
$modelDir = Join-Path $workspaceRoot "models\qwen3-tts\checkpoints"
$profileDir = Join-Path $serviceRoot "data\profiles"
$outputDir = Join-Path $workspaceRoot "models\qwen3-tts\outputs"
$sharedProtocolSrc = Join-Path $workspaceRoot "bobogen-protocol\src"
$sharedKitSrc = Join-Path $workspaceRoot "bobogen-service-kit\src"
$port = if ($env:QWEN3_TTS_PORT) { $env:QWEN3_TTS_PORT } else { "5116" }

if (-not (Test-Path $pythonExe)) { throw "Python executable not found: $pythonExe" }
if ($usePortableRuntime -and (-not (Test-Path $portableLauncher))) { throw "Portable Python launcher not found: $portableLauncher" }
if ($usePortableRuntime -and (-not (Test-Path $servicePackages))) { throw "Service packages not found: $servicePackages" }
if (-not (Test-Path $modelDir)) { throw "Qwen3-TTS checkpoints not found: $modelDir" }

New-Item -ItemType Directory -Force -Path $profileDir | Out-Null
New-Item -ItemType Directory -Force -Path $outputDir | Out-Null

$cacheRoot = Join-Path $workspaceRoot "models\qwen3-tts"

Set-Location $serviceRoot
$env:PYTHONPATH = "$serviceRoot;$sharedProtocolSrc;$sharedKitSrc"
$env:QWEN3_TTS_MODEL_DIR = $modelDir
$env:QWEN3_TTS_PROFILE_DIR = $profileDir
$env:QWEN3_TTS_OUTPUT_DIR = $outputDir
$env:HF_HOME = Join-Path $cacheRoot "hf-home"
$env:HUGGINGFACE_HUB_CACHE = Join-Path $env:HF_HOME "hub"
$env:HF_HUB_CACHE = $env:HUGGINGFACE_HUB_CACHE
$env:MODELSCOPE_CACHE = Join-Path $cacheRoot "modelscope-cache"
$env:MODELSCOPE_CACHE_HOME = $env:MODELSCOPE_CACHE
$env:TORCH_HOME = Join-Path $cacheRoot "torch-cache"
$env:HF_HUB_OFFLINE = if ($env:HF_HUB_OFFLINE) { $env:HF_HUB_OFFLINE } else { "1" }
$env:HF_HUB_DISABLE_XET = if ($env:HF_HUB_DISABLE_XET) { $env:HF_HUB_DISABLE_XET } else { "1" }
$env:PYTORCH_CUDA_ALLOC_CONF = if ($env:PYTORCH_CUDA_ALLOC_CONF) { $env:PYTORCH_CUDA_ALLOC_CONF } else { "garbage_collection_threshold:0.85,max_split_size_mb:128" }
$env:QWEN3_TTS_USE_BF16 = if ($env:QWEN3_TTS_USE_BF16) { $env:QWEN3_TTS_USE_BF16 } else { "true" }
$env:QWEN3_TTS_PRELOAD_ON_STARTUP = if ($env:QWEN3_TTS_PRELOAD_ON_STARTUP) { $env:QWEN3_TTS_PRELOAD_ON_STARTUP } else { "false" }

Write-Host "Using Python: $pythonExe"
Write-Host "Starting qwen3-tts-service on http://127.0.0.1:$port"

if ($usePortableRuntime) {
    & $pythonExe $portableLauncher --repo-root $workspaceRoot --packages $servicePackages --module uvicorn -- app.main:create_app --factory --host 127.0.0.1 --port $port
} else {
    & $pythonExe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port $port
}
