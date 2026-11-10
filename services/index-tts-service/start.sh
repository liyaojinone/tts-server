#!/usr/bin/env bash
# start.sh — IndexTTS2 Service 启动脚本
set -euo pipefail

SERVICE_ROOT="$(cd "$(dirname "$0")" && pwd)"
WORKSPACE_ROOT="$(cd "$SERVICE_ROOT/../.." && pwd)"

PYTHON_EXE="${INDEXTTS_PYTHON:-${SERVICE_ROOT}/.venv/bin/python}"
REPO_DIR="${WORKSPACE_ROOT}/models/index-tts/repo"
MODEL_DIR="${WORKSPACE_ROOT}/models/index-tts/checkpoints"
PROFILE_DIR="${SERVICE_ROOT}/data/profiles"
OUTPUT_DIR="${WORKSPACE_ROOT}/models/index-tts/outputs"

if [ ! -f "$PYTHON_EXE" ]; then
    echo "ERROR: venv 不存在，请先运行: bash setup.sh"
    exit 1
fi

mkdir -p "$PROFILE_DIR" "$OUTPUT_DIR"
cd "$SERVICE_ROOT"

export PYTHONPATH="${SERVICE_ROOT}:${WORKSPACE_ROOT}/bobogen-protocol/src:${WORKSPACE_ROOT}/bobogen-service-kit/src:${REPO_DIR}"
export INDEXTTS_REPO_DIR="${REPO_DIR}"
export INDEXTTS_MODEL_DIR="${MODEL_DIR}"
export INDEXTTS_PROFILE_DIR="${PROFILE_DIR}"
export INDEXTTS_OUTPUT_DIR="${OUTPUT_DIR}"
export INDEXTTS_USE_FP16="true"
# 抑制长句激活值造成的显存碎片（Windows 不支持 expandable_segments，统一用 GC 阈值方案）
export PYTORCH_CUDA_ALLOC_CONF="${PYTORCH_CUDA_ALLOC_CONF:-garbage_collection_threshold:0.85,max_split_size_mb:128}"
export INDEXTTS_USE_CUDA_KERNEL="true"
export INDEXTTS_USE_DEEPSPEED="false"
export INDEXTTS_USE_ACCEL="false"
export INDEXTTS_USE_TORCH_COMPILE="false"
export INDEXTTS_PRELOAD_ON_STARTUP="${INDEXTTS_PRELOAD_ON_STARTUP:-false}"

echo "Using Python: $PYTHON_EXE"
echo "REPO:         $INDEXTTS_REPO_DIR"
echo "MODEL:        $INDEXTTS_MODEL_DIR"
echo "Starting index-tts-service on http://0.0.0.0:5104"

exec "$PYTHON_EXE" -m uvicorn app.main:create_app --factory --host 0.0.0.0 --port 5104
