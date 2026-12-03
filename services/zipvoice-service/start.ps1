$ErrorActionPreference = "Stop"

$serviceRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$workspaceRoot = Split-Path -Parent (Split-Path -Parent $serviceRoot)
$defaultPython = Join-Path $workspaceRoot "runtime\python\cp311\python.exe"
$portableLauncher = Join-Path $workspaceRoot "runtime\portable_python_launcher.py"
$servicePackages = Join-Path $serviceRoot ".venv\Lib\site-packages"
$usePortableRuntime = -not [bool]$env:ZIPVOICE_PYTHON
$pythonExe = if ($env:ZIPVOICE_PYTHON) { $env:ZIPVOICE_PYTHON } else { $defaultPython }
$repoDir = Join-Path $workspaceRoot "models\zipvoice\repo"
$modelDir = Join-Path $workspaceRoot "models\zipvoice\checkpoints"
$vocoderDir = Join-Path $workspaceRoot "models\zipvoice\vocos-24khz"
$profileDir = Join-Path $serviceRoot "data\profiles"
$outputDir = Join-Path $workspaceRoot "models\zipvoice\outputs"
$sharedProtocolSrc = Join-Path $workspaceRoot "bobogen-protocol\src"
$sharedKitSrc = Join-Path $workspaceRoot "bobogen-service-kit\src"
$port = if ($env:ZIPVOICE_PORT) { $env:ZIPVOICE_PORT } else { "5117" }

if (-not (Test-Path $pythonExe)) { throw "Python executable not found: $pythonExe" }
if ($usePortableRuntime -and (-not (Test-Path $portableLauncher))) { throw "Portable Python launcher not found: $portableLauncher" }
if ($usePortableRuntime -and (-not (Test-Path $servicePackages))) { throw "Service packages not found: $servicePackages" }
if (-not (Test-Path $repoDir)) { throw "ZipVoice repo not found: $repoDir" }
if (-not (Test-Path $modelDir)) { throw "ZipVoice checkpoints not found: $modelDir" }

New-Item -ItemType Directory -Force -Path $profileDir | Out-Null
New-Item -ItemType Directory -Force -Path $outputDir | Out-Null

$cacheRoot = Join-Path $workspaceRoot "models\zipvoice"

Set-Location $serviceRoot
$env:PYTHONPATH = "$serviceRoot;$sharedProtocolSrc;$sharedKitSrc;$repoDir"
$env:ZIPVOICE_REPO_DIR = $repoDir
$env:ZIPVOICE_MODEL_DIR = $modelDir
$env:ZIPVOICE_VOCODER_DIR = $vocoderDir
$env:ZIPVOICE_PROFILE_DIR = $profileDir
$env:ZIPVOICE_OUTPUT_DIR = $outputDir
$env:HF_HOME = Join-Path $cacheRoot "hf-home"
$env:HUGGINGFACE_HUB_CACHE = Join-Path $env:HF_HOME "hub"
$env:HF_HUB_CACHE = $env:HUGGINGFACE_HUB_CACHE
$env:MODELSCOPE_CACHE = Join-Path $cacheRoot "modelscope-cache"
$env:MODELSCOPE_CACHE_HOME = $env:MODELSCOPE_CACHE
$env:TORCH_HOME = Join-Path $cacheRoot "torch-cache"
$env:HF_HUB_OFFLINE = if ($env:HF_HUB_OFFLINE) { $env:HF_HUB_OFFLINE } else { "1" }
$env:HF_HUB_DISABLE_XET = if ($env:HF_HUB_DISABLE_XET) { $env:HF_HUB_DISABLE_XET } else { "1" }
$env:PYTORCH_CUDA_ALLOC_CONF = if ($env:PYTORCH_CUDA_ALLOC_CONF) { $env:PYTORCH_CUDA_ALLOC_CONF } else { "garbage_collection_threshold:0.85,max_split_size_mb:128" }
$env:ZIPVOICE_PRELOAD_ON_STARTUP = if ($env:ZIPVOICE_PRELOAD_ON_STARTUP) { $env:ZIPVOICE_PRELOAD_ON_STARTUP } else { "false" }

Write-Host "Using Python: $pythonExe"
Write-Host "Starting zipvoice-service on http://127.0.0.1:$port"

if ($usePortableRuntime) {
    & $pythonExe $portableLauncher --repo-root $workspaceRoot --packages $servicePackages --module uvicorn -- app.main:create_app --factory --host 127.0.0.1 --port $port
} else {
    & $pythonExe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port $port
}
