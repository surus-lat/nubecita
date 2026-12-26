"""Resolvers de artefactos LLM agnósticos al origen (HF, ModelScope, OCI) (PR-19B).

Módulo stdlib-only sin dependencias externas. Soporta inyección de `fetcher`
para tests deterministas y consultas reales vía `urllib.request`.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from .contracts import ArtifactFormat, ModelManifest

JsonFetcher = Callable[[str], Any]

_QUANT_PATTERNS = (
    "Q4_K_M",
    "Q4_K_S",
    "Q5_K_M",
    "Q6_K",
    "Q8_0",
    "Q4_0",
    "FP16",
    "BF16",
)


def default_http_get_json(url: str, timeout: float = 15.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "nubecita-runtime-resolver/0.1", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def infer_family(model_id: str, architecture: str = "") -> str:
    text = f"{model_id} {architecture}".lower()
    if "qwen4" in text or "qwen_4" in text:
        return "qwen4_moe" if "moe" in text or "a3b" in text or "35b" in text else "qwen4"
    if "qwen3.8" in text or "qwen3_8" in text:
        return "qwen3"
    if "qwen3.6" in text or "qwen3_6" in text:
        return "qwen3_6_moe" if "moe" in text or "a3b" in text or "35b" in text else "qwen3"
    if "qwen3.5" in text or "qwen3_5" in text:
        return "qwen3_5_moe" if "moe" in text or "a3b" in text or "35b" in text else "qwen35"
    if "qwen3" in text:
        return "qwen3"
    if "qwen2" in text:
        return "qwen2"
    if "deepseek" in text:
        return "deepseek"
    if "kimi" in text:
        return "kimi"
    if "minicpm" in text:
        return "minicpm"
    if "nemotron" in text:
        return "nemotron_h"
    if "ergo" in text:
        return "ergo"
    if "flux" in text:
        return "flux"
    if "hunyuan" in text:
        return "hunyuan"
    if "cohere" in text or "transcribe" in text:
        return "cohere_asr"
    if "voxtral" in text:
        return "voxtral"
    if "granite" in text:
        return "granite"
    if "ocria" in text:
        return "ocria"
    if "libra-tts" in text or "higgs-tts" in text or "drama" in text:
        return "tts"
    if "llama" in text:
        return "llama"
    if "gemma" in text:
        return "gemma"
    if "mistral" in text:
        return "mistral"
    return "generic"


def infer_quant(filename: str, preferred_quant: str = "") -> str:
    upper = filename.upper()
    for q in _QUANT_PATTERNS:
        if q in upper:
            return q
    if preferred_quant:
        return preferred_quant.upper()
    return ""


def infer_format(filename: str) -> Optional[ArtifactFormat]:
    lower = filename.lower()
    if lower.endswith(".gguf"):
        return "gguf"
    if lower.endswith(".asmbin"):
        return "asmbin"
    if lower.endswith(".safetensors"):
        return "safetensors"
    if lower.endswith(".onnx"):
        return "onnx"
    return None


def estimate_vram_mb(size_bytes: int, artifact_format: ArtifactFormat, kv_overhead_mb: int = 1024) -> int:
    if size_bytes <= 0:
        return kv_overhead_mb
    weights_mb = max(1, (size_bytes + (1024 * 1024) - 1) // (1024 * 1024))
    if artifact_format in ("gguf", "asmbin"):
        return weights_mb + kv_overhead_mb
    return int(weights_mb * 1.15) + kv_overhead_mb


def _pick_artifact_file(
    files: list[dict[str, Any]],
    preferred_quant: str = "",
    preferred_formats: tuple[ArtifactFormat, ...] = ("asmbin", "gguf", "safetensors", "onnx"),
) -> Optional[dict[str, Any]]:
    candidates: list[tuple[int, int, dict[str, Any]]] = []
    pref_q = preferred_quant.strip().upper()
    for entry in files:
        name = str(entry.get("rfilename") or entry.get("name") or entry.get("path") or "")
        fmt = infer_format(name)
        if fmt is None or fmt not in preferred_formats:
            continue
        quant = infer_quant(name)
        if pref_q and quant and quant != pref_q:
            continue
        if pref_q and not quant and pref_q not in name.upper():
            continue
        fmt_rank = preferred_formats.index(fmt)
        quant_rank = 0 if (pref_q and quant == pref_q) else 1
        candidates.append((fmt_rank, quant_rank, entry))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], int(item[2].get("size") or 0)))
    return candidates[0][2]


class HFModelAdapter:
    """Resuelve modelos desde Hugging Face Hub API (`/api/models/<repo>`)."""

    source_name = "hf"

    def __init__(self, fetcher: Optional[JsonFetcher] = None):
        self._fetcher = fetcher or default_http_get_json

    async def resolve(
        self,
        model_ref: str,
        preferred_quant: str = "",
        preferred_formats: tuple[ArtifactFormat, ...] = ("gguf", "asmbin", "safetensors"),
    ) -> ModelManifest:
        repo = model_ref[3:] if model_ref.startswith("hf:") else model_ref
        url = f"https://huggingface.co/api/models/{repo}?blobs=true"
        meta = self._fetcher(url)
        siblings = meta.get("siblings") or []
        files = []
        for s in siblings:
            lfs = s.get("lfs") or {}
            files.append(
                {
                    "name": s.get("rfilename", ""),
                    "size": int(lfs.get("size") or s.get("size") or 0),
                    "sha256": str(lfs.get("sha256") or ""),
                }
            )
        picked = _pick_artifact_file(files, preferred_quant=preferred_quant, preferred_formats=preferred_formats)
        if not picked:
            raise ValueError(f"sin artefacto compatible en HF {repo} (quant={preferred_quant or any})")
        fname = picked["name"]
        fmt = infer_format(fname) or "gguf"
        quant = infer_quant(fname, preferred_quant=preferred_quant)
        size_bytes = int(picked.get("size") or 0)
        cfg = meta.get("config") or {}
        archs = cfg.get("architectures") or []
        arch = str(archs[0]) if archs else ""
        tags = [str(t) for t in (meta.get("tags") or [])]
        pipeline = infer_pipeline_tag(repo, str(meta.get("pipeline_tag") or ""), tags)
        has_mmproj = any("mmproj" in str(f.get("name") or "").lower() for f in files)
        requires_mmproj = pipeline == "image-text-to-text" and (fmt == "gguf" or has_mmproj)
        est_vram = estimate_vram_mb(size_bytes, fmt, kv_overhead_mb=2048 if pipeline == "image-text-to-text" else 1024)
        min_gpus, shm_mb = infer_gpu_and_shm(est_vram)
        return ModelManifest(
            source="hf",
            model_id=repo,
            family=infer_family(repo, arch),
            architecture=arch,
            artifact_format=fmt,
            quantization=quant,
            artifact_url=f"https://huggingface.co/{repo}/resolve/main/{fname}",
            sha256=str(picked.get("sha256") or ""),
            size_bytes=size_bytes,
            estimated_vram_mb=est_vram,
            pipeline_tag=pipeline,
            requires_mmproj=requires_mmproj,
            gated=bool(meta.get("gated")),
            min_gpus=min_gpus,
            shm_mb=shm_mb,
            api_endpoint=_PIPELINE_ENDPOINTS.get(pipeline, "/v1/chat/completions"),
        )


class ModelScopeModelAdapter:
    """Resuelve modelos desde ModelScope API (`/api/v1/models/<repo>/repo/files`)."""

    source_name = "ms"

    def __init__(self, fetcher: Optional[JsonFetcher] = None):
        self._fetcher = fetcher or default_http_get_json

    async def resolve(
        self,
        model_ref: str,
        preferred_quant: str = "",
        preferred_formats: tuple[ArtifactFormat, ...] = ("gguf", "asmbin", "safetensors"),
    ) -> ModelManifest:
        repo = model_ref[3:] if model_ref.startswith("ms:") else model_ref
        url = f"https://modelscope.cn/api/v1/models/{repo}/repo/files?Revision=master&Recursive=True"
        resp = self._fetcher(url)
        data = resp.get("Data") or resp.get("data") or {}
        raw_files = data.get("Files") or data.get("files") or []
        files = [
            {
                "name": str(f.get("Path") or f.get("Name") or ""),
                "size": int(f.get("Size") or 0),
                "sha256": str(f.get("Sha256") or ""),
            }
            for f in raw_files
            if str(f.get("Type") or "blob").lower() != "tree"
        ]
        picked = _pick_artifact_file(files, preferred_quant=preferred_quant, preferred_formats=preferred_formats)
        if not picked:
            raise ValueError(f"sin artefacto compatible en ModelScope {repo} (quant={preferred_quant or any})")
        fname = picked["name"]
        fmt = infer_format(fname) or "gguf"
        quant = infer_quant(fname, preferred_quant=preferred_quant)
        size_bytes = int(picked.get("size") or 0)
        return ModelManifest(
            source="ms",
            model_id=repo,
            family=infer_family(repo),
            architecture="",
            artifact_format=fmt,
            quantization=quant,
            artifact_url=f"https://modelscope.cn/models/{repo}/resolve/master/{fname}",
            sha256=str(picked.get("sha256") or ""),
            size_bytes=size_bytes,
            estimated_vram_mb=estimate_vram_mb(size_bytes, fmt),
        )


class ModelArtifactResolver:
    """Fachada unificada para resolver `hf:<id>` o `ms:<id>` a `ModelManifest`."""

    def __init__(
        self,
        hf: Optional[HFModelAdapter] = None,
        ms: Optional[ModelScopeModelAdapter] = None,
    ):
        self.adapters = {
            "hf": hf or HFModelAdapter(),
            "ms": ms or ModelScopeModelAdapter(),
        }

    async def resolve(
        self,
        model_ref: str,
        preferred_quant: str = "",
        preferred_formats: tuple[ArtifactFormat, ...] = ("gguf", "asmbin", "safetensors"),
    ) -> ModelManifest:
        ref = (model_ref or "").strip()
        if ref.startswith("ms:"):
            return await self.adapters["ms"].resolve(
                ref, preferred_quant=preferred_quant, preferred_formats=preferred_formats
            )
        if ref.startswith("hf:"):
            return await self.adapters["hf"].resolve(
                ref, preferred_quant=preferred_quant, preferred_formats=preferred_formats
            )
        # Default a HF cuando se pasa `org/model` sin prefijo
        if re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", ref):
            return await self.adapters["hf"].resolve(
                f"hf:{ref}", preferred_quant=preferred_quant, preferred_formats=preferred_formats
            )
        raise ValueError(f"referencia de modelo inválida: {model_ref}")


_PIPELINE_ENDPOINTS = {
    "text-generation": "/v1/chat/completions",
    "image-text-to-text": "/v1/chat/completions",
    "image-to-text": "/v1/chat/completions",
    "feature-extraction": "/v1/embeddings",
    "automatic-speech-recognition": "/v1/audio/transcriptions",
    "text-to-speech": "/v1/audio/speech",
    "text-to-image": "/v1/images/generations",
}


def infer_pipeline_tag(model_id: str, meta_pipeline: str = "", tags: list[str] | None = None) -> str:
    if meta_pipeline in _PIPELINE_ENDPOINTS:
        return meta_pipeline
    text = f"{model_id} {' '.join(tags or [])}".lower()
    if any(k in text for k in ("text-to-image", "flux", "hunyuanimage", "krea-2", "image-generation")):
        return "text-to-image"
    if any(k in text for k in ("automatic-speech-recognition", "transcribe", "voxtral", "asr")):
        return "automatic-speech-recognition"
    if any(k in text for k in ("text-to-speech", "tts", "drama-3")):
        return "text-to-speech"
    if any(k in text for k in ("feature-extraction", "embed", "contrastive", "retrieval")):
        return "feature-extraction"
    if any(k in text for k in ("image-to-text", "ocria", "ocr")):
        return "image-to-text"
    if any(k in text for k in ("image-text-to-text", "docling", "-vl", "vision", "multimodal")):
        return "image-text-to-text"
    return "text-generation"


def infer_gpu_and_shm(estimated_vram_mb: int, single_gpu_vram_mb: int = 24576) -> tuple[int, int]:
    if estimated_vram_mb <= single_gpu_vram_mb:
        return 1, 0
    min_gpus = max(2, (estimated_vram_mb + single_gpu_vram_mb - 1) // single_gpu_vram_mb)
    # Potencia de 2 para tensor parallelism (2, 4, 8)
    tp = 2
    while tp < min_gpus and tp < 8:
        tp *= 2
    shm_mb = 8192 if tp == 2 else 16384
    return tp, shm_mb


def catalog_requirements_matrix() -> list[dict[str, Any]]:
    """Matriz de requerimientos por tipo de modelo del catálogo DL (2026-12-08)."""
    return [
        {
            "pipeline": "text-generation",
            "label": "LLM Chat / Code / Reasoning (0-3B .. 70B+)",
            "examples": ["Qwen/Qwen3-0.6B", "openbmb/MiniCPM5-15B-A2.5B", "Amazon-FMR/Ergo"],
            "formats": ["asmbin", "gguf", "safetensors"],
            "endpoint": "/v1/chat/completions",
            "engines": ["llm-asm-cpu-os (T1 0GB <=2B)", "vllm-container", "llamacpp-microvm"],
            "requirements": "0-3B: 2 GB RAM (0 GB disco en llm-asm-cpu-os); 12-32B: 1x24 GB VRAM; 32-70B+: 2-4x GPU TP + 8-16 GB /dev/shm + 20-60 GB disco.",
        },
        {
            "pipeline": "image-text-to-text",
            "label": "VLM / Multimodal (Visión + Texto)",
            "examples": ["ibm-granite/granite-docling-v2-2b", "Qwen/Qwen4-35B-A3B", "deepseek-ai/DeepSeek-V4.1-Flash-1017"],
            "formats": ["safetensors", "gguf (+mmproj)"],
            "endpoint": "/v1/chat/completions",
            "engines": ["vllm-container", "llamacpp-microvm"],
            "requirements": "Requiere tower visual (mmproj/CLIP/SigLIP) + +1.5-4 GB VRAM extra para tokens de imagen; no elegible para llm.asm.",
        },
        {
            "pipeline": "image-to-text",
            "label": "OCR / Document Parsing",
            "examples": ["llamaindex/OCRia-nano-1", "ibm-granite/granite-docling-v2-2b"],
            "formats": ["onnx", "safetensors"],
            "endpoint": "/v1/chat/completions",
            "engines": ["audio-onnx-container", "vllm-container"],
            "requirements": "ONNX Runtime (CPU o CUDA EP) con 2-4 GB RAM y 10 GB disco; VLM OCR requiere GPU >= 8 GB VRAM.",
        },
        {
            "pipeline": "feature-extraction",
            "label": "Embeddings & Retrieval Multimodal",
            "examples": ["mistralai/Mistral-Multimodal-Embed-1B", "elix3r/gemma4-12b-with-proj-ltx-2.5-GGUF"],
            "formats": ["safetensors", "gguf", "onnx"],
            "endpoint": "/v1/embeddings",
            "engines": ["vllm-container", "llamacpp-microvm", "audio-onnx-container"],
            "requirements": "Modo --task embed / --embedding; 1B-3B corre en 4 GB VRAM; variantes multimodales requieren mmproj.",
        },
        {
            "pipeline": "automatic-speech-recognition",
            "label": "ASR / Transcripción en Tiempo Real",
            "examples": ["CohereLabs/cohere-transcribe-2.0", "mistralai/Voxtral-Mini-4B-Realtime-Arabic"],
            "formats": ["safetensors", "onnx"],
            "endpoint": "/v1/audio/transcriptions",
            "engines": ["audio-onnx-container"],
            "requirements": "Frontend de audio (mel/conformer) + ffmpeg; 0-3B en 4 GB VRAM o CPU; realtime 4B requiere GPU >= 8 GB VRAM.",
        },
        {
            "pipeline": "text-to-image",
            "label": "Generación de Imágenes / Diffusion",
            "examples": ["black-forest-labs/FLUX.1-dev", "nvidia/Nemotron-Labs-Image-30B-A3B", "tencent/HunyuanImage-3.0"],
            "formats": ["safetensors"],
            "endpoint": "/v1/images/generations",
            "engines": ["diffusers-container"],
            "requirements": "GPU CUDA/ROCm >= 16-24 GB VRAM (BF16/FP8), 16 GB RAM host, 35+ GB disco; modelos gated (FLUX.1-dev) requieren HF_TOKEN.",
        },
        {
            "pipeline": "text-to-speech",
            "label": "TTS / Síntesis de Voz",
            "examples": ["Ekam/Libra-TTS", "bosonai/higgs-tts-3-4b", "fishaudio/drama-3"],
            "formats": ["safetensors", "onnx"],
            "endpoint": "/v1/audio/speech",
            "engines": ["audio-onnx-container"],
            "requirements": "Vocoder + codec en GPU >= 8 GB VRAM (o ONNX CPU para 0-3B); artefactos MLX solo Apple Silicon (rechazados en Linux/PVE).",
        },
    ]
