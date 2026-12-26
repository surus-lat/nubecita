#!/usr/bin/env python3
"""Tests de resolver, launch_builder, probe y calibración cluster para Issue #19."""
import asyncio
import os
import sys
import unittest

# app.py exige el dominio público al importarse; los tests API usan TestClient.
os.environ.setdefault("CLOUD_DOMAIN", "cloud.test.invalid")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtimes import (
    AcceleratorSpec,
    FirmwareSpec,
    HFModelAdapter,
    ModelArtifactResolver,
    ModelManifest,
    ModelScopeModelAdapter,
    RuntimeNotEligible,
    RuntimePlanner,
    build_pve_two_pass_spec,
    build_qemu_kvm_cmd,
    catalog_requirements_matrix,
    infer_gpu_and_shm,
    infer_pipeline_tag,
    parse_asm_llm_os_output,
    parse_gpumux_serial_output,
    parse_m0_serial_output,
    validate_pve_iso_upload_dir,
)
from runtimes.contracts import NodeRuntimeView


class TestIssue19RuntimesAndFieldCalibration(unittest.TestCase):
    def test_resolver_hf_and_modelscope_with_mock_fetchers(self):
        def fake_hf_fetch(url: str):
            self.assertIn("huggingface.co/api/models/Qwen/Qwen3-0.6B-GGUF", url)
            return {
                "config": {"architectures": ["Qwen3ForCausalLM"]},
                "siblings": [
                    {"rfilename": "README.md", "size": 2048},
                    {
                        "rfilename": "Qwen3-0.6B-Q8_0.gguf",
                        "size": 639446688,
                        "lfs": {"size": 639446688, "sha256": "abc123"},
                    },
                    {
                        "rfilename": "Qwen3-0.6B-Q4_K_M.gguf",
                        "size": 400000000,
                        "lfs": {"size": 400000000, "sha256": "def456"},
                    },
                ],
            }

        def fake_ms_fetch(url: str):
            self.assertIn("modelscope.cn/api/v1/models/Qwen/Qwen3-0.6B/repo/files", url)
            return {
                "Data": {
                    "Files": [
                        {"Path": "qwen3-0.6b-q8_0.asmbin", "Size": 643469504, "Sha256": "14dc92c1"},
                        {"Path": "config.json", "Size": 512, "Type": "blob"},
                    ]
                }
            }

        resolver = ModelArtifactResolver(
            hf=HFModelAdapter(fetcher=fake_hf_fetch),
            ms=ModelScopeModelAdapter(fetcher=fake_ms_fetch),
        )

        m_hf = asyncio.run(resolver.resolve("hf:Qwen/Qwen3-0.6B-GGUF", preferred_quant="Q8_0"))
        self.assertEqual(m_hf.source, "hf")
        self.assertEqual(m_hf.family, "qwen3")
        self.assertEqual(m_hf.artifact_format, "gguf")
        self.assertEqual(m_hf.quantization, "Q8_0")
        self.assertEqual(m_hf.sha256, "abc123")
        self.assertGreater(m_hf.estimated_vram_mb, 1600)

        # Default sin prefijo -> HF
        m_default = asyncio.run(resolver.resolve("Qwen/Qwen3-0.6B-GGUF", preferred_quant="Q4_K_M"))
        self.assertEqual(m_default.quantization, "Q4_K_M")

        m_ms = asyncio.run(
            resolver.resolve(
                "ms:Qwen/Qwen3-0.6B",
                preferred_quant="Q8_0",
                preferred_formats=("asmbin", "gguf"),
            )
        )
        self.assertEqual(m_ms.source, "ms")
        self.assertEqual(m_ms.artifact_format, "asmbin")
        self.assertEqual(m_ms.sha256, "14dc92c1")

        with self.assertRaises(ValueError):
            asyncio.run(resolver.resolve("invalid_ref_no_slash"))

    def test_llm_asm_cpu_os_t1_zero_disk_and_nvrm_abi_gate(self):
        planner = RuntimePlanner()
        asmbin_model = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3-0.6B",
            family="qwen3",
            artifact_format="asmbin",
            quantization="Q8_0",
            size_bytes=643469504,
            estimated_vram_mb=1650,
        )
        epyc_node = NodeRuntimeView(
            node_id="proxmox-epyc-7352",
            online=True,
            free_cpu=16,
            free_ram_mb=29696,
            free_disk_gb=0,  # 0 GB disco: kernel+initrd en RAM
            accelerators=(
                AcceleratorSpec(
                    vendor="cpu",
                    arch_family="x86_64_avx2",
                    model="AMD EPYC 7352",
                    vram_mb=29696,
                ),
            ),
            supported_boot_modes=frozenset({"multiboot-baremetal"}),
            supported_deliveries=frozenset({"host-cache-block"}),
        )
        plan_auto = planner.select(asmbin_model, [epyc_node], requested_engine="auto", required_tier="T1")
        self.assertEqual(plan_auto.engine_id, "llm-asm-cpu-os")
        self.assertEqual(plan_auto.achieved_tier, "T1")
        self.assertTrue(plan_auto.fallback_used)

        plan = planner.select(asmbin_model, [epyc_node], requested_engine="llm-asm-cpu-os", required_tier="T1")
        self.assertEqual(plan.engine_id, "llm-asm-cpu-os")
        self.assertEqual(plan.achieved_tier, "T1")
        self.assertEqual(plan.launch_spec.os_disk_gb, 0)
        self.assertEqual(plan.launch_spec.boot_mode, "multiboot-baremetal")
        self.assertFalse(plan.fallback_used)

        qemu_cmd = build_qemu_kvm_cmd(
            plan,
            kernel_path="/tmp/asm-llm-os.elf",
            initrd_path="/tmp/qwen3-0.6b-q8_0.asmbin",
            prompt="What is 2+2?",
            max_tokens=32,
        )
        self.assertIn("-enable-kvm", qemu_cmd)
        self.assertIn("host", qemu_cmd)
        self.assertIn("/tmp/asm-llm-os.elf", qemu_cmd)
        self.assertIn("/tmp/qwen3-0.6b-q8_0.asmbin", qemu_cmd)

        # cluster.surus.lat tiene driver 590.48.01: llm-asm-linux-nvrm debe rechazar ABI incompatible
        cluster_vm100 = NodeRuntimeView(
            node_id="cluster-vm100",
            online=True,
            free_cpu=16,
            free_ram_mb=32768,
            free_disk_gb=50,
            accelerators=(
                AcceleratorSpec(
                    vendor="nvidia",
                    arch_family="ampere",
                    model="RTX 3090",
                    compute_cap="8.6",
                    vram_mb=24576,
                    pcie_addr="0000:06:1c.0",
                    firmware=FirmwareSpec(nvrm_abi="590.48.01"),
                ),
            ),
            supported_boot_modes=frozenset({"linux-vm"}),
            supported_deliveries=frozenset({"host-cache-block"}),
        )
        with self.assertRaises(RuntimeNotEligible):
            planner.select(asmbin_model, [cluster_vm100], requested_engine="llm-asm-linux-nvrm", required_tier="T0")

    def test_pve_two_pass_builder_and_serial_probes(self):
        planner = RuntimePlanner()
        qwen = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen3-0.6B-GGUF",
            family="qwen3",
            artifact_format="gguf",
            quantization="Q8_0",
            size_bytes=609 * 1024 * 1024,
            estimated_vram_mb=1200,
        )
        a5000_node = NodeRuntimeView(
            node_id="pve-a5000",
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
                    firmware=FirmwareSpec(gsp_version="610.43.02", blob_crc32="0DEF2D78"),
                ),
            ),
            supported_boot_modes=frozenset({"uefi-baremetal"}),
            supported_deliveries=frozenset({"embedded-iso-block"}),
        )
        plan_t0 = planner.select(qwen, [a5000_node], requested_engine="llm-asm-uefi", required_tier="T0")
        two_pass = build_pve_two_pass_spec(
            plan_t0,
            vmid=9102,
            name="llmasm-a5000-test",
            storage="local",
            mapping_id="rtx-a5000",
            iso_filename="qwen3-a5000.iso",
        )
        self.assertEqual(two_pass.iso_storage_relpath, "local:iso/qwen3-a5000.iso")
        self.assertEqual(two_pass.config_payload["bios"], "ovmf")
        self.assertEqual(two_pass.config_payload["machine"], "q35")
        self.assertEqual(two_pass.config_payload["hostpci0"], "mapping=rtx-a5000,rombar=0,pcie=1")
        self.assertEqual(two_pass.config_payload["serial0"], "serial0=socket")

        with self.assertRaises(ValueError):
            validate_pve_iso_upload_dir("iso")

        m0_err = parse_m0_serial_output(
            "GSP.DAT loaded CRC32=0DEF2D78\nM1 ERR: BooterLoad failed\n"
            "SEC2_MB0=0000000000000001 SEC2_CPUCTL=0000000000000010\nm0> "
        )
        self.assertTrue(m0_err.ready)
        self.assertEqual(m0_err.tier_observed, "T0")
        self.assertEqual(m0_err.gsp_crc32, "0DEF2D78")
        self.assertIn("BooterLoad failed", m0_err.error)

        os_log = (
            "  CPU   : AMD EPYC 7352 24-Core Processor (AVX2+FMA)\n"
            "  SMP   : 16/16 x86-64 cores online (APIC INIT-SIPI-SIPI, lock-free)\n"
            "  RAM   : 2047 MiB | Arena: 3 MiB | Boot: 149.52 ms\n"
            "  Model : Qwen3-0.6B Q8_0 (614 MiB @ 0x00448000, 28L, ctx=2048)\n"
            "[asm-llm-os] prefill: 24 tok in 70.90 ms (338.53 tok/s)\n"
            "[asm-llm-os] decode : 30 tok in 711.20 ms (42.18 tok/s, cores=16) ctx=54/2048\n"
        )
        os_probe = parse_asm_llm_os_output(os_log)
        self.assertTrue(os_probe.ready)
        self.assertEqual(os_probe.tier_observed, "T1")
        self.assertEqual(os_probe.model_name, "Qwen3-0.6B")
        self.assertEqual(os_probe.smp_online, 16)
        self.assertAlmostEqual(os_probe.prefill_tps, 338.53)
        self.assertAlmostEqual(os_probe.decode_tps, 42.18)


    def test_dl_catalog_all_pipelines_and_multigpu(self):
        matrix = catalog_requirements_matrix()
        pipelines = {r["pipeline"] for r in matrix}
        self.assertEqual(
            pipelines,
            {
                "text-generation",
                "image-text-to-text",
                "image-to-text",
                "feature-extraction",
                "automatic-speech-recognition",
                "text-to-image",
                "text-to-speech",
            },
        )
        self.assertEqual(infer_pipeline_tag("black-forest-labs/FLUX.1-dev"), "text-to-image")
        self.assertEqual(infer_pipeline_tag("CohereLabs/cohere-transcribe-2.0"), "automatic-speech-recognition")
        self.assertEqual(infer_pipeline_tag("Ekam/Libra-TTS"), "text-to-speech")
        self.assertEqual(infer_pipeline_tag("llamaindex/OCRia-nano-1"), "image-to-text")
        self.assertEqual(infer_pipeline_tag("mistralai/Mistral-Multimodal-Embed-1B"), "feature-extraction")

        tp, shm = infer_gpu_and_shm(40000)
        self.assertEqual(tp, 2)
        self.assertEqual(shm, 8192)

        planner = RuntimePlanner()
        dual_gpu_node = NodeRuntimeView(
            node_id="pve-dual-3090",
            online=True,
            free_cpu=16,
            free_ram_mb=65536,
            free_disk_gb=200,
            accelerators=(
                AcceleratorSpec(vendor="nvidia", arch_family="ampere", model="RTX 3090", compute_cap="8.6", vram_mb=24576),
                AcceleratorSpec(vendor="nvidia", arch_family="ampere", model="RTX 3090", compute_cap="8.6", vram_mb=24576),
                AcceleratorSpec(vendor="cpu", arch_family="x86_64_avx2", model="EPYC", vram_mb=32768),
            ),
            supported_boot_modes=frozenset({"oci-container", "linux-microvm", "multiboot-baremetal"}),
            supported_deliveries=frozenset({"oci-volume", "host-cache-block"}),
        )

        # VLM 35B multi-GPU con mmproj -> vllm-container (nunca llm.asm)
        vlm = ModelManifest(
            source="hf",
            model_id="Qwen/Qwen4-35B-A3B",
            family="qwen4_moe",
            artifact_format="safetensors",
            quantization="BF16",
            size_bytes=36000000000,
            estimated_vram_mb=40000,
            pipeline_tag="image-text-to-text",
            requires_mmproj=True,
            min_gpus=2,
            shm_mb=8192,
            api_endpoint="/v1/chat/completions",
        )
        vlm_plan = planner.select(vlm, [dual_gpu_node], requested_engine="auto", required_tier="T1")
        self.assertEqual(vlm_plan.engine_id, "vllm-container")
        self.assertEqual(vlm_plan.achieved_tier, "T1")

        # Diffusion -> diffusers-container
        flux = ModelManifest(
            source="hf",
            model_id="black-forest-labs/FLUX.1-dev",
            family="flux",
            artifact_format="safetensors",
            quantization="BF16",
            size_bytes=24000000000,
            estimated_vram_mb=22000,
            pipeline_tag="text-to-image",
            gated=True,
            api_endpoint="/v1/images/generations",
        )
        flux_plan = planner.select(flux, [dual_gpu_node], requested_engine="auto", required_tier="T1")
        self.assertEqual(flux_plan.engine_id, "diffusers-container")

        # ASR -> audio-onnx-container
        asr = ModelManifest(
            source="hf",
            model_id="CohereLabs/cohere-transcribe-2.0",
            family="cohere_asr",
            artifact_format="safetensors",
            quantization="FP16",
            size_bytes=4000000000,
            estimated_vram_mb=6000,
            pipeline_tag="automatic-speech-recognition",
            api_endpoint="/v1/audio/transcriptions",
        )
        asr_plan = planner.select(asr, [dual_gpu_node], requested_engine="auto", required_tier="T1")
        self.assertEqual(asr_plan.engine_id, "audio-onnx-container")

    def test_api_runtimes_and_quick_llm_endpoints(self):
        import os
        import tempfile
        from fastapi.testclient import TestClient

        with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
            os.environ.setdefault("CLOUDAPI_DB", tmp.name)
            import app as app_mod

            orig_db = app_mod.DB
            app_mod.DB = tmp.name
            app_mod._credit_rates_init()

            async def _fake_nodes():
                return [
                    NodeRuntimeView(
                        node_id="pve-test",
                        online=True,
                        free_cpu=16,
                        free_ram_mb=32768,
                        free_disk_gb=200,
                        accelerators=(
                            AcceleratorSpec(vendor="cpu", arch_family="x86_64_avx2", model="EPYC", vram_mb=32768),
                            AcceleratorSpec(vendor="nvidia", arch_family="ampere", model="RTX 3090", compute_cap="8.6", vram_mb=24576),
                        ),
                        supported_boot_modes=frozenset({"multiboot-baremetal", "linux-microvm", "oci-container"}),
                        supported_deliveries=frozenset({"host-cache-block", "oci-volume", "virtio-blk-raw"}),
                    )
                ]

            orig_nodes = app_mod._cluster_runtime_nodes
            app_mod._cluster_runtime_nodes = _fake_nodes
            app_mod.app.dependency_overrides[app_mod.current_client] = lambda: {"id": "cli-test", "name": "test"}
            try:
                client = TestClient(app_mod.app)
                rt = client.get("/runtimes")
                self.assertEqual(rt.status_code, 200)
                rt_data = rt.json()
                self.assertEqual(len(rt_data["catalog_requirements"]), 7)
                engine_ids = {e["engine_id"] for e in rt_data["engines"]}
                self.assertIn("llm-asm-cpu-os", engine_ids)
                self.assertIn("diffusers-container", engine_ids)
                self.assertIn("audio-onnx-container", engine_ids)

                # Crear endpoint bare-metal (0 GB disco, llm-asm-cpu-os T1)
                ep = client.post(
                    "/endpoints",
                    json={
                        "model_id": "Qwen/Qwen3-0.6B",
                        "name": "qwen3-bm",
                        "quant": "Q8_0",
                        "pipeline_tag": "text-generation",
                        "artifact_format": "asmbin",
                        "size_bytes": 643469504,
                        "estimated_vram_mb": 1650,
                    },
                )
                self.assertEqual(ep.status_code, 200, ep.text)
                ep_data = ep.json()
                self.assertEqual(ep_data["engine_id"], "llm-asm-cpu-os")
                self.assertEqual(ep_data["achieved_tier"], "T1")
                self.assertEqual(ep_data["os_disk_gb"], 0)
                self.assertEqual(ep_data["api_endpoint"], "/v1/chat/completions")

                lst = client.get("/endpoints")
                self.assertEqual(lst.status_code, 200)
                self.assertEqual(len(lst.json()), 1)

                dlt = client.delete(f"/endpoints/{ep_data['id']}")
                self.assertEqual(dlt.status_code, 200)
                self.assertEqual(len(client.get("/endpoints").json()), 0)
            finally:
                app_mod.app.dependency_overrides.pop(app_mod.current_client, None)
                app_mod._cluster_runtime_nodes = orig_nodes
                app_mod.DB = orig_db


class TestGpuMuxIntegration(unittest.TestCase):
    def _node(self, boot_modes=("uefi-baremetal", "multiboot-baremetal", "linux-microvm", "oci-container")):
        return NodeRuntimeView(
            node_id="pve-test",
            online=True,
            free_cpu=16,
            free_ram_mb=65536,
            free_disk_gb=200,
            accelerators=(
                AcceleratorSpec(vendor="cpu", arch_family="x86_64_avx2", model="EPYC", vram_mb=32768),
                AcceleratorSpec(
                    vendor="nvidia", arch_family="ampere", model="RTX A5000", compute_cap="8.6",
                    vram_mb=24576, pcie_addr="0000:01:00.0",
                    firmware=FirmwareSpec(gsp_version="610.43.02", vbios_era="ga10x-ampere", nvrm_abi="590.48.01"),
                ),
            ),
            supported_boot_modes=frozenset(boot_modes),
            supported_deliveries=frozenset({"embedded-iso-block", "host-cache-block", "oci-volume", "http-put"}),
        )

    def _model(self, mid="Qwen/Qwen3-8B", size_mb=6144, vram_mb=8192):
        return ModelManifest(
            source="hf", model_id=mid, family="qwen3", artifact_format="asmbin",
            quantization="Q8_0", size_bytes=size_mb * 1024 * 1024, estimated_vram_mb=vram_mb,
            pipeline_tag="text-generation",
        )

    def test_gpumux_serial_probe_ready_and_incomplete(self):
        token = "0123456789abcdef0123456789abcdef"
        raw = (
            "M0 EFI x64\nExitBootServices OK\nGPUMUX: Ring-0 ready\n"
            f"NET: http://10.0.2.15:8080\nNET: Bearer {token}\nm0> "
        )
        r = parse_gpumux_serial_output(raw)
        self.assertTrue(r.ready, r.error)
        self.assertEqual(r.runtime_kind, "gpumux-uefi")
        self.assertEqual(r.bearer_token, token)
        self.assertEqual(r.http_host, "10.0.2.15:8080")
        bad = parse_gpumux_serial_output("M0 EFI x64\nm0> ")
        self.assertFalse(bad.ready)
        self.assertIn("Bearer", bad.error)
        err = parse_gpumux_serial_output(raw + "\nM1 ERR: BooterLoad failed")
        self.assertFalse(err.ready)

    def test_cpu_first_stage1_for_small_model(self):
        from gpu_mux.planner import BestFitLeasePlanner
        from runtimes import default_engine_registry
        planner = BestFitLeasePlanner(default_engine_registry())
        small = self._model(mid="Qwen/Qwen3-0.6B", size_mb=614, vram_mb=1650)
        # sin GPUs en el nodo: solo puede ganar CPU-first (llm-asm-cpu-os)
        node = NodeRuntimeView(
            node_id="pve-cpu", online=True, free_cpu=16, free_ram_mb=32768, free_disk_gb=200,
            accelerators=(AcceleratorSpec(vendor="cpu", arch_family="x86_64_avx2", model="EPYC", vram_mb=32768),),
            supported_boot_modes=frozenset({"multiboot-baremetal"}),
            supported_deliveries=frozenset({"embedded-iso-block"}),
        )
        plan = planner.plan_endpoint("ep-cpu", small, [node], required_tier="T1")
        self.assertEqual(plan.action, "boot_cpu_standalone")
        self.assertEqual(plan.engine_id, "llm-asm-cpu-os")
        self.assertIsNone(plan.lease)

    def test_boot_lease_then_reuse_best_fit(self):
        from gpu_mux.planner import BestFitLeasePlanner
        from runtimes import default_engine_registry
        planner = BestFitLeasePlanner(default_engine_registry())
        node = self._node()
        m1 = self._model()
        plan1 = planner.plan_endpoint("ep-1", m1, [node], requested_engine="gpumux-uefi", required_tier="T0")
        self.assertEqual(plan1.action, "boot_lease")
        self.assertEqual(plan1.engine_id, "gpumux-uefi")
        self.assertIsNotNone(plan1.lease)
        self.assertEqual(plan1.slot.slot_id, 0)
        self.assertEqual(plan1.quota.total_mb % 2, 0)
        from dataclasses import replace as _dc_replace
        lease1 = _dc_replace(plan1.lease, state="READY")
        # Segunda request chica-pero-no-CPU-first: debe reusar el lease (slot 1)
        m2 = self._model(mid="Qwen/Qwen3-4B", size_mb=4096, vram_mb=6000)
        plan2 = planner.plan_endpoint("ep-2", m2, [node], active_leases=[lease1], requested_engine="gpumux-uefi", required_tier="T0")
        self.assertEqual(plan2.action, "reuse_lease")
        self.assertEqual(plan2.lease.lease_id, lease1.lease_id)
        self.assertEqual(plan2.slot.slot_id, 1)
        # Reclamar slot 0 no libera el lease; reclamar ambos lo deja idle y evictable
        after_one = plan2.lease.without_slot(0, now_epoch=1000.0)
        self.assertIsNone(after_one.idle_since_epoch)
        after_all = after_one.without_slot(1, now_epoch=1000.0)
        self.assertEqual(after_all.idle_since_epoch, 1000.0)
        self.assertEqual(planner.reclaimable_leases([after_all], now_epoch=1000.0 + 301), [after_all])

    def test_launch_builder_multigpu_and_diskless_esp(self):
        from runtimes import RuntimePlanner, default_engine_registry
        planner = RuntimePlanner(default_engine_registry())
        node = self._node()
        plan = planner.select(self._model(), [node], requested_engine="gpumux-uefi", required_tier="T0")
        self.assertEqual(plan.weight_delivery.strategy, "http-put")
        self.assertEqual(plan.launch_spec.readonly_blocks, ())
        spec = build_pve_two_pass_spec(plan, 9001, "gpumux-test", mapping_ids=("3090", "a5000"), esp_disk_volid="local:local/esp.qcow2")
        self.assertIn("mapping=3090,rombar=0,pcie=1", spec.config_payload["hostpci0"])
        self.assertIn("mapping=a5000,rombar=0,pcie=1", spec.config_payload["hostpci1"])
        self.assertEqual(spec.config_payload.get("boot"), "order=scsi0")
        cmd = build_qemu_kvm_cmd(
            plan, esp_img_path="/tmp/gpumux-esp.img", ovmf_code_path="/usr/share/OVMF/OVMF_CODE_4M.fd",
            ovmf_vars_path="/tmp/ovmf_vars.fd", hostfwd_port=18080, accel="tcg",
        )
        joined = " ".join(cmd)
        self.assertIn("qemu-xhci", joined)
        self.assertIn("usb-storage,drive=usb,bootindex=1", joined)
        self.assertIn("e1000,netdev=n0", joined)
        self.assertIn("hostfwd=tcp::18080-:8080", joined)
        self.assertIn("unit=1,format=raw,file=/tmp/ovmf_vars.fd", joined)

    def test_mux_admin_client_wire_contract(self):
        import hashlib
        import io
        import json as _json
        from runtimes.mux_client import GpuMuxAdminClient, build_endpoint_headers

        captured = {}

        class _Resp:
            status = 200

            def read(self):
                return _json.dumps({"slot_id": 3, "state": "READY", "endpoint_id": "ep-x", "model": "Qwen/Qwen3-8B"}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["headers"] = {k.lower(): v for k, v in req.headers.items()}
            captured["data"] = req.data
            return _Resp()

        client = GpuMuxAdminClient("http://127.0.0.1:18080", "ab" * 16, host_header="10.0.2.15:8080", urlopen_fn=fake_urlopen)
        slot = client.create_endpoint(endpoint_id="ep-x", model="Qwen/Qwen3-8B", family="qwen3", vram_quota_bytes=2 * 1024 * 1024)
        self.assertEqual(slot.slot_id, 3)
        self.assertEqual(captured["headers"]["authorization"], "Bearer " + "ab" * 16)
        self.assertEqual(captured["headers"]["host"], "10.0.2.15:8080")
        payload = b"weights-bytes"
        client.upload_weights(3, payload)
        self.assertEqual(len("/admin/slots/3/weights"), 22)
        self.assertTrue(captured["url"].endswith("/admin/slots/3/weights"))
        self.assertEqual(captured["headers"]["x-expected-sha256"], hashlib.sha256(payload).hexdigest())
        client.delete_endpoint(3)
        self.assertEqual(len("/admin/endpoints/3"), 18)
        self.assertTrue(captured["url"].endswith("/admin/endpoints/3"))
        with self.assertRaises(ValueError):
            client.create_endpoint(endpoint_id="ep-y", model="m", family="qwen3", vram_quota_bytes=3)
        self.assertEqual(build_endpoint_headers("ep-x")["X-Endpoint-Id"], "ep-x")

    def test_api_gpumux_boot_reuse_leases_and_resolve(self):
        import os
        import tempfile
        from fastapi.testclient import TestClient

        with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
            os.environ.setdefault("CLOUDAPI_DB", tmp.name)
            import app as app_mod

            orig_db = app_mod.DB
            app_mod.DB = tmp.name
            app_mod._credit_rates_init()
            node = self._node()

            async def _fake_nodes():
                return [node]

            orig_nodes = app_mod._cluster_runtime_nodes
            orig_resolver = app_mod._MODEL_RESOLVER
            app_mod._cluster_runtime_nodes = _fake_nodes
            app_mod.app.dependency_overrides[app_mod.current_client] = lambda: {"id": "cli-test", "name": "test"}

            mock_model = self._model()

            class _FakeResolver:
                async def resolve(self, mid, preferred_quant="Q8_0"):
                    return mock_model

            app_mod._MODEL_RESOLVER = _FakeResolver()
            try:
                client = TestClient(app_mod.app)
                rt = client.get("/runtimes")
                self.assertEqual(rt.status_code, 200)
                mux = [e for e in rt.json()["engines"] if e["engine_id"] == "gpumux-uefi"]
                self.assertEqual(len(mux), 1)
                self.assertEqual(mux[0]["max_slots"], 8)

                def _create(name, size_mb, vram):
                    return client.post("/endpoints", json={
                        "model_id": "Qwen/Qwen3-8B", "name": name, "quant": "Q8_0",
                        "engine": "gpumux-uefi", "required_tier": "T0",
                        "pipeline_tag": "text-generation", "artifact_format": "asmbin",
                        "size_bytes": size_mb * 1024 * 1024, "estimated_vram_mb": vram,
                    })

                r1 = _create("mux-1", 6144, 8192)
                self.assertEqual(r1.status_code, 200, r1.text)
                d1 = r1.json()
                self.assertEqual(d1["engine_id"], "gpumux-uefi")
                self.assertEqual(d1["placement_action"], "boot_lease")
                self.assertTrue(d1["lease_id"])
                self.assertEqual(d1["slot_id"], 0)
                self.assertEqual(d1["vram_quota_mb"] % 2, 0)

                r2 = _create("mux-2", 4096, 6000)
                self.assertEqual(r2.status_code, 200, r2.text)
                d2 = r2.json()
                self.assertEqual(d2["placement_action"], "reuse_lease")
                self.assertEqual(d2["lease_id"], d1["lease_id"])
                self.assertEqual(d2["slot_id"], 1)

                leases = client.get("/leases")
                self.assertEqual(leases.status_code, 200, leases.text)
                self.assertEqual(len(leases.json()), 1)
                self.assertEqual(len(leases.json()[0]["used_slots"]), 2)
                self.assertEqual(leases.json()[0]["max_slots"], 8)

                res = client.get("/models/resolve?id=Qwen/Qwen3-8B&quant=Q8_0&engine=gpumux-uefi&required_tier=T0")
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.json()["plan"]["placement_action"], "reuse_lease")

                self.assertEqual(client.delete(f"/endpoints/{d1['id']}").status_code, 200)
                self.assertIsNone(client.get("/leases").json()[0]["idle_since_epoch"])
                self.assertEqual(client.delete(f"/endpoints/{d2['id']}").status_code, 200)
                self.assertIsNotNone(client.get("/leases").json()[0]["idle_since_epoch"])
            finally:
                app_mod.app.dependency_overrides.pop(app_mod.current_client, None)
                app_mod._cluster_runtime_nodes = orig_nodes
                app_mod._MODEL_RESOLVER = orig_resolver
                app_mod.DB = orig_db


if __name__ == "__main__":
    unittest.main()
