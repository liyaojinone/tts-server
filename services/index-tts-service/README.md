# index-tts-service

Protocol-compliant `IndexTTS2` service built on top of the shared local TTS packages.

## Prerequisites

- `models/index-tts/repo` must exist
- `models/index-tts/checkpoints` must contain the downloaded model files
- `services/index-tts-service/.venv` must be available

## Run

Use the bundled script:

```powershell
.\start.ps1
```

The service starts without loading `IndexTTS2` by default. Profile registration only writes the reference asset; the model is loaded lazily on the first synthesis request. Set `INDEXTTS_PRELOAD_ON_STARTUP=true` when a warm startup is explicitly required.

Or run directly:

```bash
python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 5104
```

Base URL:

```text
http://127.0.0.1:5104
```

Health check:

```powershell
.\healthcheck.ps1
```

## Current behavior

- serves `/v1/health`
- serves `/v1/voices`
- serves `/v1/synthesize`
- serves `/v1/clone`
- serves `/v1/clone/{task_id}/status`
- supports cloned reusable voice profiles
- supports independent emotion reference audio through `parameters.extra.emotion_reference_audio`
- loads the model lazily on synthesis and reuses the same loaded instance across requests
- writes generated audio into `models/index-tts/outputs`

## 显存与性能

官方 `IndexTTS2` 有两块“本不必常驻”的模型会被无条件放进显存：

1. Qwen 情感分类模型（约 1.1GB，构造时 `device_map="auto"` 直接上卡）——只在 `use_emo_text`（文本描述情感）时参与推理，本服务不传该参数。
2. 语义编码器 `semantic_model`（w2v-BERT-2.0，fp32 约 1.15GB）——只在“换参考音频”时编码一次。

6GB 显卡上，模型常驻 5.15GB 加桌面占用 0.5GB 已越过 6.14GB 边界，激活值全部退回 WDDM 共享内存：加载完 `free=0 MiB`，同一句 22 字要 42 秒（RTF 7.6）。只搬 Qwen 远远不够（RTF 仍是 7.7），必须把语义编码器也搬走。因此 `app/runtime_tuning.py` 按**总显存**自动分两档，`_ensure_tts()` 构造完成后应用：

| 档位 | 条件 | 行为 |
| --- | --- | --- |
| `full` | 总显存 ≥ 8 GiB | 完全走官方原始路径：两块模型都留在显存，零改动、零音质风险 |
| `low` | 总显存 < 8 GiB | 语义编码器与 Qwen 情感模型都搬 CPU，避免溢出 |

`full` 档还有兜底：加载完若剩余显存低于 900 MiB（被桌面或其他进程吃掉），仍会自动把语义编码器搬走，不会悄悄退化成共享内存。

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `INDEXTTS_VRAM_PROFILE` | `auto` | 显存档位：`auto`（按总显存自动选 `full`/`low`）/ `full` / `low`，强制覆盖自动判断 |
| `INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU` | 跟随档位 | `true`/`false` 强制决定 Qwen 情感模型是否留在显存（不设则跟随档位） |
| `INDEXTTS_SEMANTIC_DEVICE` | `auto` | 语义编码器所在设备：`auto`（跟随档位）/ `cpu` / `cuda` |
| `INDEXTTS_CFM_STEPS` | 未设置 | 覆盖官方写死的 `diffusion_steps = 25`（`indextts/infer_v2.py:637`）；不建议降低 |
| `INDEXTTS_CFM_CFG` | 未设置 | 覆盖官方写死的 `inference_cfg_rate = 0.7`（`indextts/infer_v2.py:638`）；设 0 等于关闭 CFG |
| `PYTORCH_CUDA_ALLOC_CONF` | `garbage_collection_threshold:0.85,max_split_size_mb:128` | 由 `app/runtime_tuning.py` 在导入时自动注入（外部已设置则尊重外部值）。没有它，模型搬回 CPU 后 reserved 仍停在 5.3 GiB，6GB 卡溢出不会消失（实测 RTF 2.46 → 6.59）。Windows 不支持 `expandable_segments` |

实测（RTX 3060 Laptop 6GB，fp16，5 秒参考音频，22 字句子）：

| 配置 | 加载后 free | 单句耗时 | RTF |
| --- | --- | --- | --- |
| 官方默认（两块都在显存） | 0 MiB | 42.0 s | 7.67 |
| 只搬 Qwen 情感模型 | 0 MiB | 41.0 s | 7.67 |
| 再搬语义编码器（默认行为） | 1026 MiB | **13.1 s** | **2.46** |
| 默认行为 + 12 步 + 关 CFG | — | 12.7 s | 2.17 |

结论：显存不足是唯一主因，`PYTORCH_CUDA_ALLOC_CONF` 只是缓解；语义编码器搬走后 reserved 降到 4.5 GiB 以内，长句不再回退。代价是每个新参考音频多 2–3 秒（CPU 编码），同一参考音频的后续请求命中 `cache_spk_cond`，没有额外开销。

降步数在修好显存后只剩约 12% 收益，且会牺牲音质，因此默认不启用，只保留环境变量用于极限场景。详细对比见 `BoboVoxClient/docs/接口/自定义协议接口/IndexTTS2/IndexTTS2-2.0-实测与优化.md`。

### 参考音频裁剪

官方引擎在 `indextts/infer_v2.py:435` 已把参考音频截到 15 秒，但实测参考音频长度会线性抬高峰值显存：

| 参考音频 | 峰值显存 |
| --- | --- |
| 4 s | 5.47 GiB |
| 8 s | 5.68 GiB |
| 15 s | **6.17 GiB**（越过 6 GiB 边界，RTF 由约 3 退化到 5 以上） |

15 秒恰好是引擎上限，等于默认允许所有用户吃到最坏情况。因此 `synthesize()` 在调用引擎前会把参考音频（含情感参考音频）裁剪到 8 秒以内，官方仓库保持与上游一致。

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `INDEXTTS_MAX_REFERENCE_SECONDS` | `8` | 参考音频裁剪上限（秒）；设为 `0` 关闭裁剪。无法解码的音频按原样放行，不阻断合成 |

## 情感参数

引擎 `infer()` 只认 `emo_vector`（8 维数值）、`use_emo_text` + `emo_text`（走 Qwen 情感分类）和 `emo_alpha`（强度），
而上行协议给的是语义化参数。`app/emotion.py` 负责这层翻译，客户端与网关都不需要改：

| 上行参数 | 翻译结果 |
| --- | --- |
| `parameters.emotion="happy"` | `emo_vector=[0.8, 0, 0, 0, 0, 0, 0, 0]` |
| `parameters.emotion="neutral"` | calm 位 `0.5625`（与引擎"无情感时默认 calm"一致） |
| `parameters.emotion_intensity=0.5` | `emo_alpha=0.5` |
| `parameters.instruction="用颤抖的声音说"` | `use_emo_text=true, emo_text=...` |
| `extra.emo_vector` | 原样透传，不做偏置与封顶 |
| `extra.use_emo_text/emo_text` | 优先于 `parameters.instruction` |

8 维顺序由官方固定（`indextts/infer_v2.py:743`）：高兴、愤怒、悲伤、恐惧、反感、低落、惊讶、自然。
预设标签的数值复刻官方 WebUI 的 `normalize_emo_vec`（乘以情感偏置、总和封顶 0.8，`infer_v2.py:340-354`），
API 路径的 `infer()` 不做这一步，所以必须在服务层补上，否则情感强度会明显强于 WebUI。

优先级：`extra.emo_vector` → `extra.emo_text` → `parameters.instruction` → `parameters.emotion`。
请求带了情感参考音频时后两者让位——引擎在 `emo_vector`/`use_emo_text` 存在时会丢弃情感参考音频
（`infer_v2.py:396-399`），而客户端在参考音频模式下会同时带上 `parameters.emotion` 和一句模板化的
instruction，照搬会把这个本来可用的链路打坏。

响应头 `X-Emotion-Source` 会回传本次实际生效的来源（`extra.emo_vector` / `extra.emo_text` /
`instruction` / `emotion` / `none`），便于排查。

> 文本描述情感依赖 Qwen 情感分类：默认在 CPU 上跑，单次约 +10 秒；显存富余时可设
> `INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU=true` 把它留在显存（约 1.1GB，单次约 5 秒，6GB 卡上会拖慢整体推理）。

## Gateway provider

The gateway provider id is:

```text
indextts-default
```
