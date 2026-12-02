$ErrorActionPreference = "Stop"

$serviceRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$workspaceRoot = Split-Path -Parent (Split-Path -Parent $serviceRoot)
$defaultPython = Join-Path $workspaceRoot "runtime\python\cp311\python.exe"
$portableLauncher = Join-Path $workspaceRoot "runtime\portable_python_launcher.py"
$servicePackages = Join-Path $serviceRoot ".venv\Lib\site-packages"
$usePortableRuntime = -not [bool]$env:INDEXTTS_25_PYTHON
$pythonExe = if ($env:INDEXTTS_25_PYTHON) { $env:INDEXTTS_25_PYTHON } else { $defaultPython }
$repoDir = Join-Path $workspaceRoot "models\index-tts-2_5\repo"
$modelDir = Join-Path $workspaceRoot "models\index-tts-2_5\checkpoints"
$profileDir = Join-Path $serviceRoot "data\profiles"
$outputDir = Join-Path $workspaceRoot "models\index-tts-2_5\outputs"
$sharedProtocolSrc = Join-Path $workspaceRoot "bobogen-protocol\src"
$sharedKitSrc = Join-Path $workspaceRoot "bobogen-service-kit\src"
$port = if ($env:INDEXTTS_25_PORT) { $env:INDEXTTS_25_PORT } else { "5115" }

if (-not (Test-Path $pythonExe)) {
    throw "Python executable not found: $pythonExe"
}
if ($usePortableRuntime -and (-not (Test-Path $portableLauncher))) { throw "Portable Python launcher not found: $portableLauncher" }
if ($usePortableRuntime -and (-not (Test-Path $servicePackages))) { throw "Service packages not found: $servicePackages" }

if (-not (Test-Path $repoDir)) {
    throw "IndexTTS-2.5 repo not found: $repoDir"
}

if (-not (Test-Path $modelDir)) {
    throw "IndexTTS-2.5 checkpoints not found: $modelDir"
}

New-Item -ItemType Directory -Force -Path $profileDir | Out-Null
New-Item -ItemType Directory -Force -Path $outputDir | Out-Null

$cacheRoot = Join-Path $workspaceRoot "models\index-tts-2_5"

Set-Location $serviceRoot
$env:PYTHONPATH = "$serviceRoot;$sharedProtocolSrc;$sharedKitSrc;$repoDir"
$env:INDEXTTS_25_REPO_DIR = $repoDir
$env:INDEXTTS_25_MODEL_DIR = $modelDir
$env:INDEXTTS_25_PROFILE_DIR = $profileDir
$env:INDEXTTS_25_OUTPUT_DIR = $outputDir
$env:HF_HOME = Join-Path $cacheRoot "hf-home"
$env:HUGGINGFACE_HUB_CACHE = Join-Path $env:HF_HOME "hub"
$env:HF_HUB_CACHE = $env:HUGGINGFACE_HUB_CACHE
$env:MODELSCOPE_CACHE = Join-Path $cacheRoot "modelscope-cache"
$env:MODELSCOPE_CACHE_HOME = $env:MODELSCOPE_CACHE
$env:TORCH_HOME = Join-Path $cacheRoot "torch-cache"
$env:HF_HUB_OFFLINE = if ($env:HF_HUB_OFFLINE) { $env:HF_HUB_OFFLINE } else { "1" }
$env:HF_HUB_DISABLE_XET = if ($env:HF_HUB_DISABLE_XET) { $env:HF_HUB_DISABLE_XET } else { "1" }
Remove-Item Env:TRANSFORMERS_CACHE -ErrorAction SilentlyContinue

$env:INDEXTTS_USE_BF16 = if ($env:INDEXTTS_USE_BF16) { $env:INDEXTTS_USE_BF16 } else { "true" }
$env:INDEXTTS_USE_QWEN_EMO = if ($env:INDEXTTS_USE_QWEN_EMO) { $env:INDEXTTS_USE_QWEN_EMO } else { "false" }
$env:PYTORCH_CUDA_ALLOC_CONF = if ($env:PYTORCH_CUDA_ALLOC_CONF) { $env:PYTORCH_CUDA_ALLOC_CONF } else { "garbage_collection_threshold:0.85,max_split_size_mb:128" }
$env:INDEXTTS_USE_CUDA_KERNEL = if ($env:INDEXTTS_USE_CUDA_KERNEL) { $env:INDEXTTS_USE_CUDA_KERNEL } else { "false" }
$env:INDEXTTS_USE_DEEPSPEED = if ($env:INDEXTTS_USE_DEEPSPEED) { $env:INDEXTTS_USE_DEEPSPEED } else { "false" }
$env:INDEXTTS_USE_ACCEL = if ($env:INDEXTTS_USE_ACCEL) { $env:INDEXTTS_USE_ACCEL } else { "false" }
$env:INDEXTTS_USE_TORCH_COMPILE = if ($env:INDEXTTS_USE_TORCH_COMPILE) { $env:INDEXTTS_USE_TORCH_COMPILE } else { "false" }
$env:INDEXTTS_PRELOAD_ON_STARTUP = if ($env:INDEXTTS_PRELOAD_ON_STARTUP) { $env:INDEXTTS_PRELOAD_ON_STARTUP } else { "false" }

Write-Host "Using Python: $pythonExe"
Write-Host "PYTHONPATH: $env:PYTHONPATH"
Write-Host "Preloading IndexTTS-2.5 on startup: $env:INDEXTTS_PRELOAD_ON_STARTUP"
Write-Host "Starting index-tts-2_5-service on http://127.0.0.1:$port"

if ($usePortableRuntime) {
    & $pythonExe $portableLauncher --repo-root $workspaceRoot --packages $servicePackages --module uvicorn -- app.main:create_app --factory --host 127.0.0.1 --port $port
} else {
    & $pythonExe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port $port
}
