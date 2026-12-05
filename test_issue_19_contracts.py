#!/usr/bin/env python3
"""Tests de contratos hardware-agnósticos para Issue #19 (RFC-019)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from runtimes import (
    AcceleratorRule,
    AcceleratorSpec,
    EngineCapability,
    ModelManifest,
    RuntimeNotEligible,
    RuntimePlanner,
    default_engine_registry,
)
from runtimes.contracts import NodeRuntimeView


class TestIssue19HardwareAgnosticContracts(unittest.TestCase):
    def _cluster_nodes(self):
        return [
            NodeRuntimeView(
                node_id="node-ampere",
                online=True,
                free_cpu=8,
                free_ram_mb=32768,
                free_disk_gb=100,
                accelerators=(
                    AcceleratorSpec(
                        vendor="nvidia",
                        arch_family="ampere",
                        model="RTX 3090",
                        compute_cap="8.6",
                        vram_mb=24576,
                        pcie_addr="0000:01:00.0",
                    ),
                ),
                supported_boot_modes=frozenset({"uefi-baremetal", "linux-vm", "oci-container"}),
                supported_deliveries=frozenset({"host-cache-block", "nbd-http-stream", "oci-volume"}),
            ),
            NodeRuntimeView(
                node_id="node-ada",
                online=True,
                free_cpu=16,
                free_ram_mb=65536,
                free_disk_gb=400,
                accelerators=(
                    AcceleratorSpec(
                        vendor="nvidia",
                        arch_family="ada",
                        model="RTX 4090",
                        compute_cap="8.9",
                        vram_mb=24576,
                        pcie_addr="0000:02:00.0",
                    ),
                ),
                supported_boot_modes=frozenset({"uefi-baremetal", "linux-vm", "oci-container"}),
                supported_deliveries=frozenset({"host-cache-block", "oci-volume"}),
            ),
            NodeRuntimeView(
                node_id="node-amd",
                online=True,
                free_cpu=16,
                free_ram_mb=65536,
                free_disk_gb=300,
                accelerators=(
                    AcceleratorSpec(
                        vendor="amd",
                        arch_family="rdna3",
                        model="RX 7900 XTX",
                        compute_cap="gfx1100",
                        vram_mb=24576,
                        pcie_addr="0000:03:00.0",
                    ),
                ),
                supported_boot_modes=frozenset({"linux-vm", "oci-container"}),
                supported_deliveries=frozenset({"host-cache-block", "oci-volume"}),
            ),
        ]

    def test_selects_baremetal_uefi_for_eligible_ampere_and_qwen_gguf(self):
        planner = RuntimePlanner()
        model = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3.5-35B-A3B-GGUF",
            family="qwen3_5_moe",
            artifact_format="gguf",
            quantization="Q4_K_M",
            estimated_vram_mb=21000,
        )
        plan = planner.select(model, self._cluster_nodes(), requested_engine="auto")
        self.assertEqual(plan.engine_id, "llm-asm-uefi")
        self.assertEqual(plan.node_id, "node-ampere")
        self.assertFalse(plan.fallback_used)
        self.assertEqual(plan.launch_spec.boot_mode, "uefi-baremetal")
        self.assertEqual(plan.launch_spec.os_disk_gb, 0)
        self.assertEqual(plan.launch_spec.nic_model, "e1000")
        self.assertEqual(plan.launch_spec.passthrough_pci, ("0000:01:00.0",))

    def test_automatic_fallback_when_model_or_gpu_not_baremetal_eligible(self):
        planner = RuntimePlanner()
        # 1) Arquitectura no soportada por llm-asm-uefi -> cae a vllm-container
        llama = ModelManifest(
            source="ms",
            model_id="LLM-Research/Meta-Llama-3.1-8B-Instruct",
            family="llama",
            artifact_format="safetensors",
            estimated_vram_mb=16000,
        )
        plan_llama = planner.select(llama, self._cluster_nodes(), requested_engine="auto")
        self.assertEqual(plan_llama.engine_id, "vllm-container")
        self.assertTrue(plan_llama.fallback_used)
        self.assertIn("no soportado", plan_llama.reason)

        # 2) Solo hay GPU Ada (SM89) y AMD RDNA3 -> llm-asm-uefi no aplica aún en baremetal -> fallback limpio
        non_ampere = [n for n in self._cluster_nodes() if n.node_id != "node-ampere"]
        qwen = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3-0.6B-GGUF",
            family="qwen3",
            artifact_format="gguf",
            quantization="Q8_0",
            estimated_vram_mb=1200,
        )
        plan_ada = planner.select(qwen, non_ampere, requested_engine="auto")
        self.assertEqual(plan_ada.engine_id, "vllm-container")
        self.assertTrue(plan_ada.fallback_used)

    def test_hardware_agnostic_extensibility_without_touching_planner(self):
        # Agregar soporte AMD RDNA3 o Ada bare-metal solo registra capacidad declarativa
        reg = default_engine_registry()
        reg.register(
            EngineCapability(
                engine_id="llm-asm-ada-uefi",
                boot_mode="uefi-baremetal",
                accelerator_rules=(
                    AcceleratorRule(vendor="nvidia", arch_families=("ada",), min_cc="8.9", max_cc="8.9"),
                ),
                supported_formats=("gguf",),
                supported_families=("qwen3", "qwen3_5_moe"),
                supported_quants=("Q4_K_M", "Q8_0"),
                overhead_cpu=2,
                overhead_ram_mb=1536,
                overhead_os_disk_gb=0,
                nic_model="e1000",
                firmware="ovmf",
                priority=110,
            )
        )
        planner = RuntimePlanner(reg)
        qwen = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3-0.6B-GGUF",
            family="qwen3",
            artifact_format="gguf",
            quantization="Q8_0",
            estimated_vram_mb=1200,
        )
        plan = planner.select(qwen, self._cluster_nodes())
        self.assertEqual(plan.engine_id, "llm-asm-ada-uefi")
        self.assertEqual(plan.node_id, "node-ada")

    def test_amd_node_and_owner_active_and_insufficient_vram(self):
        planner = RuntimePlanner()
        amd_only = [n for n in self._cluster_nodes() if n.node_id == "node-amd"]
        model = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3-8B",
            family="qwen3",
            artifact_format="safetensors",
            estimated_vram_mb=18000,
        )
        plan = planner.select(model, amd_only)
        self.assertEqual(plan.engine_id, "vllm-container")
        self.assertEqual(plan.accelerator.vendor, "amd")

        # VRAM insuficiente falla cerrado
        too_big = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3-72B",
            family="qwen3",
            artifact_format="gguf",
            quantization="Q4_K_M",
            estimated_vram_mb=48000,
        )
        with self.assertRaises(RuntimeNotEligible):
            planner.select(too_big, self._cluster_nodes())


if __name__ == "__main__":
    unittest.main()
