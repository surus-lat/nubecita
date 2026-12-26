#!/usr/bin/env python3
"""Tests de contratos hardware-agnósticos para Issue #19 (RFC-019 + field test A5000)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtimes import (
    AcceleratorRule,
    AcceleratorSpec,
    EngineCapability,
    FirmwareSpec,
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
                node_id="node-pve-a5000",
                online=True,
                free_cpu=8,
                free_ram_mb=32768,
                free_disk_gb=100,
                accelerators=(
                    AcceleratorSpec(
                        vendor="nvidia",
                        arch_family="ampere",
                        model="RTX A5000",
                        compute_cap="8.6",
                        vram_mb=24576,
                        pcie_addr="0000:01:00.0",
                        firmware=FirmwareSpec(
                            gsp_version="610.43.02",
                            vbios_era="ga10x-ampere",
                            blob_tag="open-gpu-kernel-modules-610.43.02",
                            blob_crc32="0DEF2D78",
                            toolchain_pin="nasm<=2.15.05",
                        ),
                    ),
                ),
                supported_boot_modes=frozenset({"uefi-baremetal", "linux-vm", "oci-container"}),
                supported_deliveries=frozenset(
                    {"embedded-iso-block", "host-cache-block", "nbd-http-stream", "oci-volume"}
                ),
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

    def test_ga10x_empirical_t0_degrades_inference_to_t1_fallback(self):
        """Field test A5000 (2026-12-05): T0 funciona (M0/e1000), T1 inferencia degrada a vllm."""
        planner = RuntimePlanner()
        qwen_small = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3-0.6B-GGUF",
            family="qwen3",
            artifact_format="gguf",
            quantization="Q8_0",
            size_bytes=609 * 1024 * 1024,
            estimated_vram_mb=1200,
        )
        plan_t1 = planner.select(qwen_small, self._cluster_nodes(), requested_engine="auto", required_tier="T1")
        self.assertEqual(plan_t1.engine_id, "vllm-container")
        self.assertEqual(plan_t1.achieved_tier, "T1")
        self.assertTrue(plan_t1.fallback_used)
        self.assertIn("T0", plan_t1.reason)

        plan_t0 = planner.select(qwen_small, self._cluster_nodes(), requested_engine="llm-asm-uefi", required_tier="T0")
        self.assertEqual(plan_t0.engine_id, "llm-asm-uefi")
        self.assertEqual(plan_t0.achieved_tier, "T0")
        self.assertEqual(plan_t0.launch_spec.pci_rombar, 0)
        self.assertEqual(plan_t0.launch_spec.probe.kind, "serial_socket")
        self.assertEqual(plan_t0.weight_delivery.pve_storage_subdir, "template/iso")

    def test_large_model_rejected_by_verified_iso_limit_and_firmware_mismatch(self):
        planner = RuntimePlanner()
        big_qwen = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3.5-35B-A3B-GGUF",
            family="qwen3_5_moe",
            artifact_format="gguf",
            quantization="Q4_K_M",
            size_bytes=20500 * 1024 * 1024,
            estimated_vram_mb=22000,
        )
        plan = planner.select(big_qwen, self._cluster_nodes(), requested_engine="auto", required_tier="T1")
        self.assertEqual(plan.engine_id, "vllm-container")
        self.assertTrue(plan.fallback_used)
        self.assertIn("excede bloque verificado", plan.reason)

        mismatched_node = NodeRuntimeView(
            node_id="node-gsp-550",
            online=True,
            free_cpu=8,
            free_ram_mb=32768,
            free_disk_gb=100,
            accelerators=(
                AcceleratorSpec(
                    vendor="nvidia",
                    arch_family="ampere",
                    model="RTX A5000",
                    compute_cap="8.6",
                    vram_mb=24576,
                    firmware=FirmwareSpec(gsp_version="550.54.10"),
                ),
            ),
            supported_boot_modes=frozenset({"uefi-baremetal"}),
            supported_deliveries=frozenset({"embedded-iso-block"}),
        )
        qwen_small = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3-0.6B-GGUF",
            family="qwen3",
            artifact_format="gguf",
            quantization="Q8_0",
            size_bytes=609 * 1024 * 1024,
            estimated_vram_mb=1200,
        )
        with self.assertRaises(RuntimeNotEligible):
            planner.select(qwen_small, [mismatched_node], requested_engine="llm-asm-uefi", required_tier="T0")

    def test_t1_baremetal_activates_declaratively_when_firmware_milestone_lands(self):
        reg = default_engine_registry()
        reg.register(
            EngineCapability(
                engine_id="llm-asm-uefi-t1",
                boot_mode="uefi-baremetal",
                accelerator_rules=(
                    AcceleratorRule(
                        vendor="nvidia",
                        arch_families=("ampere",),
                        min_cc="8.6",
                        max_cc="8.6",
                        gsp_versions=("610.43.02",),
                        blob_crc32s=("0DEF2D78",),
                        verified_tier="T1",
                    ),
                ),
                supported_formats=("gguf", "asmbin"),
                supported_families=("qwen3", "qwen3_5_moe"),
                supported_quants=("Q4_K_M", "Q8_0"),
                max_verified_model_mb=1024,
                overhead_cpu=2,
                overhead_ram_mb=1536,
                overhead_os_disk_gb=0,
                nic_model="e1000",
                firmware="ovmf",
                pci_rombar=0,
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
            size_bytes=609 * 1024 * 1024,
            estimated_vram_mb=1200,
        )
        plan = planner.select(qwen, self._cluster_nodes(), required_tier="T1")
        self.assertEqual(plan.engine_id, "llm-asm-uefi-t1")
        self.assertEqual(plan.node_id, "node-pve-a5000")
        self.assertEqual(plan.achieved_tier, "T1")
        self.assertFalse(plan.fallback_used)

    def test_amd_node_and_insufficient_vram(self):
        planner = RuntimePlanner()
        amd_only = [n for n in self._cluster_nodes() if n.node_id == "node-amd"]
        model = ModelManifest(
            source="ms",
            model_id="Qwen/Qwen3-8B",
            family="qwen3",
            artifact_format="safetensors",
            estimated_vram_mb=18000,
        )
        plan = planner.select(model, amd_only, required_tier="T1")
        self.assertEqual(plan.engine_id, "vllm-container")
        self.assertEqual(plan.accelerator.vendor, "amd")

        too_big = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3-72B",
            family="qwen3",
            artifact_format="gguf",
            quantization="Q4_K_M",
            estimated_vram_mb=48000,
        )
        with self.assertRaises(RuntimeNotEligible):
            planner.select(too_big, self._cluster_nodes(), required_tier="T1")


if __name__ == "__main__":
    unittest.main()
