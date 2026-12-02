"""运行期 Hugging Face 缓存目录必须固定在项目内（R-32）。

indextts 包的 infer_v2.py/infer.py 在 import 时把 HF_HUB_CACHE 硬编码为相对路径
./checkpoints/hf_cache。若运行期沿用该值，安装器写入 models/index-tts/hf-home/hub
的权重（facebook/w2v-bert-2.0 等）就找不到，warmup 会尝试联网并失败。
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EXPECTED_HF_HOME = ROOT / "models" / "index-tts" / "hf-home"
EXPECTED_CACHE = EXPECTED_HF_HOME / "hub"


def test_handler_pins_huggingface_cache_to_project_hf_home():
    import app.handler  # noqa: F401  # 导入即应完成环境固定

    assert os.environ["HF_HUB_CACHE"] == str(EXPECTED_CACHE)
    assert Path(os.environ["HF_HUB_CACHE"]).is_absolute()
    assert os.environ["HF_HOME"] == str(EXPECTED_HF_HOME)
    assert os.environ["HUGGINGFACE_HUB_CACHE"] == str(EXPECTED_CACHE)
    assert os.environ["HF_HUB_OFFLINE"] == "1"


def test_pin_restores_cache_after_indextts_style_override(monkeypatch):
    import app.handler as handler
    from huggingface_hub import constants

    # 模拟 indextts import 时写入相对路径的行为。
    monkeypatch.setenv("HF_HUB_CACHE", "./checkpoints/hf_cache")
    monkeypatch.setattr(constants, "HF_HUB_CACHE", "./checkpoints/hf_cache")

    handler.pin_huggingface_cache()

    assert os.environ["HF_HUB_CACHE"] == str(EXPECTED_CACHE)
    assert Path(constants.HF_HUB_CACHE) == EXPECTED_CACHE
