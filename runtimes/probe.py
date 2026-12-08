"""Parsers de probe serial para runtimes bare-metal (`m0>` UEFI y `asm-llm>` OS) (PR-19C)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


_BOOT_BANNER_RE = re.compile(
    r"Model\s*:\s*(?P<model>[^\s]+)\s+(?P<quant>[^\s]+)\s+\((?P<mib>\d+)\s+MiB\s+@\s+0x[0-9a-fA-F]+,\s+(?P<layers>\d+)L,\s+ctx=(?P<ctx>\d+)\)"
)
_SMP_RE = re.compile(r"SMP\s*:\s*(?P<online>\d+)/(?P<total>\d+)\s+x86-64 cores online")
_PREFILL_RE = re.compile(
    r"\[asm-llm-os\]\s+prefill:\s*(?P<tok>\d+)\s+tok\s+in\s+(?P<ms>[0-9.]+)\s+ms\s+\((?P<tps>[0-9.]+)\s+tok/s\)"
)
_DECODE_RE = re.compile(
    r"\[asm-llm-os\]\s+decode\s*:\s*(?P<tok>\d+)\s+tok\s+in\s+(?P<ms>[0-9.]+)\s+ms\s+\((?P<tps>[0-9.]+)\s+tok/s,\s+cores=(?P<cores>\d+)\)"
)
_GSP_CRC_RE = re.compile(r"GSP\.DAT.*?CRC32=([0-9A-Fa-f]{8})")
_SEC2_ERR_RE = re.compile(r"SEC2_MB0=([0-9A-Fa-f]{16}).*?SEC2_CPUCTL=([0-9A-Fa-f]{16})")


@dataclass(frozen=True)
class SerialProbeResult:
    runtime_kind: str
    ready: bool
    tier_observed: str
    prompt_seen: str = ""
    model_name: str = ""
    smp_online: int = 0
    prefill_tps: float = 0.0
    decode_tps: float = 0.0
    gsp_crc32: str = ""
    error: str = ""


def parse_m0_serial_output(raw_text: str) -> SerialProbeResult:
    """Evalúa salida COM1 (`serial0=socket`) del firmware UEFI `llm-asm-uefi`."""
    crc_m = _GSP_CRC_RE.search(raw_text)
    gsp_crc = crc_m.group(1).upper() if crc_m else ""
    sec2_m = _SEC2_ERR_RE.search(raw_text)

    if "M1 ERR:" in raw_text or "BooterLoad failed" in raw_text or sec2_m:
        err = "M1 BooterLoad failed"
        if sec2_m:
            err += f" (SEC2_MB0={sec2_m.group(1)}, SEC2_CPUCTL={sec2_m.group(2)})"
        return SerialProbeResult(
            runtime_kind="llm-asm-uefi",
            ready="m0>" in raw_text,
            tier_observed="T0",
            prompt_seen="m0>" if "m0>" in raw_text else "",
            gsp_crc32=gsp_crc,
            error=err,
        )

    has_prompt = "m0>" in raw_text
    if has_prompt:
        return SerialProbeResult(
            runtime_kind="llm-asm-uefi",
            ready=True,
            tier_observed="T0",
            prompt_seen="m0>",
            gsp_crc32=gsp_crc,
        )
    return SerialProbeResult(
        runtime_kind="llm-asm-uefi",
        ready=False,
        tier_observed="T0",
        gsp_crc32=gsp_crc,
        error="prompt m0> no detectado",
    )


def parse_asm_llm_os_output(raw_text: str) -> SerialProbeResult:
    """Evalúa salida serial del kernel Multiboot `02-baremetal-os` (`asm-llm-os.elf`)."""
    if "[FATAL]" in raw_text:
        line = next((ln for ln in raw_text.splitlines() if "[FATAL]" in ln), "[FATAL]")
        return SerialProbeResult(
            runtime_kind="llm-asm-cpu-os",
            ready=False,
            tier_observed="T0",
            error=line.strip(),
        )

    m_banner = _BOOT_BANNER_RE.search(raw_text)
    m_smp = _SMP_RE.search(raw_text)
    m_pre = _PREFILL_RE.search(raw_text)
    m_dec = _DECODE_RE.search(raw_text)

    model_name = m_banner.group("model") if m_banner else ""
    smp_online = int(m_smp.group("online")) if m_smp else 0
    prefill_tps = float(m_pre.group("tps")) if m_pre else 0.0
    decode_tps = float(m_dec.group("tps")) if m_dec else 0.0
    prompt_seen = "asm-llm>" if "asm-llm>" in raw_text else ""

    ready = bool(m_banner and (m_dec or prompt_seen))
    return SerialProbeResult(
        runtime_kind="llm-asm-cpu-os",
        ready=ready,
        tier_observed="T1" if ready else "T0",
        prompt_seen=prompt_seen,
        model_name=model_name,
        smp_online=smp_online,
        prefill_tps=prefill_tps,
        decode_tps=decode_tps,
        error="" if ready else "no se observó banner completo / decode en serial",
    )
