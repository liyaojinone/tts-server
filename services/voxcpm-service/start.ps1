$ErrorActionPreference = "Stop"

$serviceRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$workspaceRoot = Split-Path -Parent (Split-Path -Parent $serviceRoot)
$modelId = if ($env:VOXCPM_MODEL_ID) { $env:VOXCPM_MODEL_ID } else { "voxcpm2" }
$defaultPython = Join-Path $workspaceRoot "runtime\python\cp311\python.exe"
$portableLauncher = Join-Path $workspaceRoot "runtime\portable_python_launcher.py"
$servicePackages = Join-Path $serviceRoot ".venv\Lib\site-packages"
$usePortableRuntime = -not [bool]$env:VOXCPM_PYTHON
$pythonExe = if ($env:VOXCPM_PYTHON) { $env:VOXCPM_PYTHON } else { $defaultPython }
$repoDir = if ($env:VOXCPM_REPO_DIR) { $env:VOXCPM_REPO_DIR } else { Join-Path $workspaceRoot "models\voxcpm\repo" }
$modelDir = if ($env:VOXCPM_MODEL_DIR) { $env:VOXCPM_MODEL_DIR } else { Join-Path $workspaceRoot "models\voxcpm\checkpoints" }
$configPath = if ($env:VOXCPM_CONFIG_PATH) { $env:VOXCPM_CONFIG_PATH } else { Join-Path $modelDir "config.json" }
$modelWeightsPath = if ($env:VOXCPM_MODEL_WEIGHTS_PATH) { $env:VOXCPM_MODEL_WEIGHTS_PATH } else { Join-Path $modelDir "model.safetensors" }
$audioVaeWeightsPath = if ($env:VOXCPM_AUDIOVAE_WEIGHTS_PATH) { $env:VOXCPM_AUDIOVAE_WEIGHTS_PATH } else { Join-Path $modelDir "audiovae.pth" }
$tokenizerPath = if ($env:VOXCPM_TOKENIZER_PATH) { $env:VOXCPM_TOKENIZER_PATH } else { Join-Path $modelDir "tokenizer.json" }
$profileDir = if ($env:VOXCPM_PROFILE_DIR) { $env:VOXCPM_PROFILE_DIR } else { Join-Path $serviceRoot "data\profiles\$modelId" }
$outputDir = if ($env:VOXCPM_OUTPUT_DIR) { $env:VOXCPM_OUTPUT_DIR } else { Join-Path $workspaceRoot "models\voxcpm\outputs\$modelId" }
$expectedArchitecture = if ($env:VOXCPM_EXPECTED_ARCHITECTURE) { $env:VOXCPM_EXPECTED_ARCHITECTURE.ToLowerInvariant() } else { "voxcpm2" }
$bindHost = if ($env:VOXCPM_HOST) { $env:VOXCPM_HOST } else { "127.0.0.1" }
$port = if ($env:VOXCPM_PORT) { [int]$env:VOXCPM_PORT } else { 5105 }
$sharedProtocolSrc = Join-Path $workspaceRoot "bobogen-protocol\src"
$sharedKitSrc = Join-Path $workspaceRoot "bobogen-service-kit\src"
$repoSrc = Join-Path $repoDir "src"

if (-not (Test-Path $pythonExe)) {
    throw "Python executable not found: $pythonExe"
}
if ($usePortableRuntime -and (-not (Test-Path $portableLauncher))) { throw "Portable Python launcher not found: $portableLauncher" }
if ($usePortableRuntime -and (-not (Test-Path $servicePackages))) { throw "Service packages not found: $servicePackages" }

if (-not (Test-Path $repoDir)) {
    throw "VoxCPM repo not found: $repoDir"
}

try {
    $modelConfig = Get-Content -Raw -Path $configPath | ConvertFrom-Json
} catch {
    throw "VoxCPM config is not readable: $configPath. $($_.Exception.Message)"
}
if ($modelConfig.architecture -ne $expectedArchitecture) {
    throw "VoxCPM $modelId requires architecture '$expectedArchitecture', found '$($modelConfig.architecture)' in $configPath"
}

New-Item -ItemType Directory -Force -Path $profileDir | Out-Null
New-Item -ItemType Directory -Force -Path $outputDir | Out-Null

Set-Location $serviceRoot
$env:PYTHONPATH = "$serviceRoot;$sharedProtocolSrc;$sharedKitSrc;$repoSrc"
$env:VOXCPM_MODEL_ID = $modelId
$env:VOXCPM_REPO_DIR = $repoDir
$env:VOXCPM_MODEL_DIR = $modelDir
$env:VOXCPM_CONFIG_PATH = $configPath
$env:VOXCPM_MODEL_WEIGHTS_PATH = $modelWeightsPath
$env:VOXCPM_AUDIOVAE_WEIGHTS_PATH = $audioVaeWeightsPath
$env:VOXCPM_TOKENIZER_PATH = $tokenizerPath
$env:VOXCPM_PROFILE_DIR = $profileDir
$env:VOXCPM_OUTPUT_DIR = $outputDir
$env:VOXCPM_EXPECTED_ARCHITECTURE = $expectedArchitecture
$env:VOXCPM_HOST = $bindHost
$env:VOXCPM_PORT = $port
$env:VOXCPM_PRELOAD_ON_STARTUP = if ($env:VOXCPM_PRELOAD_ON_STARTUP) { $env:VOXCPM_PRELOAD_ON_STARTUP } else { "false" }
$env:VOXCPM_LOAD_DENOISER = if ($env:VOXCPM_LOAD_DENOISER) { $env:VOXCPM_LOAD_DENOISER } else { "false" }
$env:VOXCPM_OPTIMIZE = if ($env:VOXCPM_OPTIMIZE) { $env:VOXCPM_OPTIMIZE } else { "false" }

# 6 GB 卡跑 2B 模型处于临界状态：让分配器在占用超过 75% 时主动回收缓存块，
# 避免保留大量空闲块把显存顶到溢出（溢出到系统内存后每步前向都要走 PCIe）。
# 注意 expandable_segments 在 Windows 上不受支持，会被 torch 忽略，不要用。
if (-not $env:PYTORCH_CUDA_ALLOC_CONF) {
    $env:PYTORCH_CUDA_ALLOC_CONF = "garbage_collection_threshold:0.75"
}
# AudioVAE 默认只在编码/解码瞬间占显存，token 循环期间退回内存（省约 360 MB）。
# 实测：6 GB 卡上溢出从 899 MB 降到 243 MB，单步从 3.4 s 降到 0.27 s。
$env:VOXCPM_OFFLOAD_VAE = if ($env:VOXCPM_OFFLOAD_VAE) { $env:VOXCPM_OFFLOAD_VAE } else { "true" }

Write-Host "Model: $env:VOXCPM_MODEL_ID"
Write-Host "REPO: $env:VOXCPM_REPO_DIR"
Write-Host "MODEL: $env:VOXCPM_MODEL_DIR"
Write-Host "Architecture: $env:VOXCPM_EXPECTED_ARCHITECTURE"
Write-Host "PYTHONPATH: $env:PYTHONPATH"
Write-Host "Starting voxcpm-service on http://${bindHost}:$port"

if ($usePortableRuntime) {
    & $pythonExe $portableLauncher --repo-root $workspaceRoot --packages $servicePackages --module uvicorn -- app.main:create_app --factory --host $bindHost --port $port
} else {
    & $pythonExe -m uvicorn app.main:create_app --factory --host $bindHost --port $port
}
