"""Tests del shim Slurm (deploy/hpc/slurm_shim.py).

No requieren Slurm instalado: se reemplaza el runner de comandos por un fake
para verificar el contrato exacto que el backend consume (tmux/srun, exit
files locales, sinfo/scontrol y config/apply).
"""
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

SHIM = Path(__file__).resolve().parents[1] / "deploy" / "hpc" / "slurm_shim.py"


class SlurmShimTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nubecita-shim-test-")
        tmp = Path(self._tmp.name)
        spec = importlib.util.spec_from_file_location("slurm_shim", SHIM)
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        m = self.m
        m.JOBS_DIR = tmp / "jobs"
        m.LOG_DIR = tmp / "logs"
        m.SLURM_ETC_DIR = tmp / "etc" / "slurm"
        m.SLURM_CONF = str(m.SLURM_ETC_DIR / "slurm.conf")
        m.GRES_CONF = str(m.SLURM_ETC_DIR / "gres.conf")
        m.CGROUP_CONF = str(m.SLURM_ETC_DIR / "cgroup.conf")
        m.MUNGE_KEY = str(tmp / "etc" / "munge" / "munge.key")
        m.SLURM_STATE_DIR = tmp / "spool" / "slurm" / "state"
        m.SLURMD_SPOOL_DIR = tmp / "spool" / "slurmd"
        m.SLURM_LOG_DIR = tmp / "log" / "slurm"
        m.ROLE = "controller"
        self.calls = []
        self.tmux_alive = True
        self.squeue_rows = ""
        self.scontrol_jobs_rows = ""
        m._run = self._run
        m._systemctl = lambda *a: ""
        m._wait_active = lambda *a: "active"
        m._service_state = lambda *a: "active"

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, args, timeout=60):
        self.calls.append(list(args))
        if args[:2] == ["tmux", "has-session"]:
            return subprocess.CompletedProcess(
                args, 0 if self.tmux_alive else 1, "", "")
        if args and args[0] == "squeue":
            return subprocess.CompletedProcess(args, 0, self.squeue_rows, "")
        if args[:3] == ["scontrol", "show", "job"]:
            return subprocess.CompletedProcess(
                args, 1, "", "slurm_load_jobs error: Invalid job id specified")
        if args[:3] == ["scontrol", "show", "jobs"]:
            return subprocess.CompletedProcess(args, 0,
                                               self.scontrol_jobs_rows, "")
        if args[:3] == ["scontrol", "show", "nodes"]:
            return subprocess.CompletedProcess(
                args, 0,
                "NodeName=cmp-x-001 CPUTot=8 CPUAlloc=2 RealMemory=16384 "
                "FreeMem=12000 AllocMem=4000 State=MIXED "
                "Gres=gpu:nvidia_a10:2\n", "")
        if args and args[0] == "sinfo":
            return subprocess.CompletedProcess(
                args, 0,
                "cmp-x-001*|mixed|8|2/6/0/8|16384|12000|gpu:nvidia_a10:2\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def _new_job_wrapper(self):
        return next(c for c in self.calls
                    if c[:2] == ["tmux", "new-session"])[-1]

    def test_walltime_uses_hh_mm_ss_not_raw_seconds(self):
        self.assertEqual(self.m._slurm_time(60), "0:01:00")
        self.assertEqual(self.m._slurm_time(61), "0:01:01")
        self.assertEqual(self.m._slurm_time(3601), "1:00:01")

    def test_batch_uses_srun_tmux_and_local_exit_file(self):
        r = self.m._submit({"job_id": "hj-batch", "command": "echo hola",
                            "cpus": 2, "mem_mb": 1024, "gpus": 1,
                            "walltime_s": 90, "nodelist": "cmp-x-001"})
        self.assertEqual(r["state"], "queued")
        self.assertEqual(r["slurm_job_id"], 0)
        wrapper = self._new_job_wrapper()
        self.assertIn("srun --job-name=nub-hj-batch", wrapper)
        self.assertIn("--time=0:01:30", wrapper)
        self.assertIn("--cpus-per-task=2", wrapper)
        self.assertIn("--mem=1024M", wrapper)
        self.assertIn("--gres=gpu:1", wrapper)
        self.assertIn("--nodelist=cmp-x-001", wrapper)
        self.assertIn("bash -lc 'echo hola'", wrapper)
        self.assertNotIn("sbatch", wrapper)
        meta = json.loads((self.m.JOBS_DIR / "hj-batch.json").read_text())
        self.assertEqual(meta["tmux_session"], "nubjob-hj-batch")
        self.assertEqual(Path(meta["exit_path"]).parent, self.m.LOG_DIR)

    def test_interactive_preserves_command_and_starts_queued(self):
        r = self.m._submit({"job_id": "hj-pty", "command": "python train.py",
                            "interactive": True, "walltime_s": 600})
        self.assertEqual(r["state"], "queued")
        wrapper = self._new_job_wrapper()
        self.assertIn("--pty bash -lc 'python train.py'", wrapper)

    def test_job_state_uses_squeue_then_exit_file_and_gone(self):
        self.m._submit({"job_id": "hj-state", "command": "true",
                        "walltime_s": 60})
        meta = json.loads((self.m.JOBS_DIR / "hj-state.json").read_text())
        self.assertEqual(self.m._job_state(
            "0", job_name="hj-state",
            tmux_session="nubjob-hj-state")["state"], "PENDING")
        self.squeue_rows = "7|RUNNING|None|cmp-x-001\n"
        st = self.m._job_state("0", job_name="hj-state",
                               tmux_session="nubjob-hj-state")
        self.assertEqual(st["state"], "RUNNING")
        self.assertEqual(st["nodes"], "cmp-x-001")
        self.assertEqual(st["reason"], "")
        Path(meta["exit_path"]).write_text("0\n")
        self.assertEqual(self.m._job_state(
            "0", job_name="hj-state",
            tmux_session="nubjob-hj-state"),
            {"state": "COMPLETED", "exit_code": 0})
        Path(meta["exit_path"]).unlink()
        self.tmux_alive = False
        self.squeue_rows = ""
        self.assertEqual(self.m._job_state(
            "0", job_name="hj-state",
            tmux_session="nubjob-hj-state")["state"], "GONE")

    def test_scontrol_by_name_recovers_short_job_timing(self):
        """Un job que terminó entre polls debe devolver ID y tiempos.

        Sin StartTime/EndTime el backend lo liquidaría con runtime 0 y
        reembolsaría el hold completo.
        """
        self.scontrol_jobs_rows = (
            'JobId=42 JobName=nub-hj-short UserId=root(0) '
            'JobState=COMPLETED Reason=None NodeList=cmp-x-001 '
            'StartTime=2026-12-26T00:00:10 EndTime=2026-12-26T00:01:10 '
            'ExitCode=0:0\n')
        st = self.m._job_state("0", job_name="hj-short",
                               tmux_session="nubjob-hj-short")
        self.assertEqual(st["slurm_job_id"], 42)
        self.assertEqual(st["state"], "COMPLETED")
        self.assertEqual(st["nodes"], "cmp-x-001")
        self.assertEqual(st["started_at"],
                         self.m._slurm_epoch("2026-12-26T00:00:10"))
        self.assertEqual(st["finished_at"],
                         self.m._slurm_epoch("2026-12-26T00:01:10"))
        self.assertEqual(st["finished_at"] - st["started_at"], 60)

    def test_sinfo_parser_and_scontrol_fallback(self):
        nodes = self.m._sinfo_nodes()
        self.assertEqual(nodes[0]["name"], "cmp-x-001")
        self.assertEqual(nodes[0]["free_cpus"], 6)
        self.assertEqual(nodes[0]["free_mem_mb"], 12000)
        self.assertEqual(nodes[0]["gpus"], "2")
        self.m._run = lambda args, timeout=60: (
            subprocess.CompletedProcess(args, 1, "", "no")
            if args[0] == "sinfo" else self._run(args, timeout))
        nodes = self.m._sinfo_nodes()
        self.assertEqual(nodes[0]["name"], "cmp-x-001")
        self.assertEqual(nodes[0]["free_cpus"], 6)
        self.assertEqual(nodes[0]["gpus"], "2")

    def test_apply_config_writes_files_and_restarts_services(self):
        from unittest.mock import patch
        with patch.object(self.m.shutil, "chown") as chown:
            code, obj = self.m._apply_config({
                "slurm_conf": "ClusterName=t\n",
                "gres_conf": "Name=gpu Type=nvidia_a10 File=/dev/nvidia0\n",
                "munge_key": b"key".hex()})
        self.assertEqual(code, 200)
        self.assertEqual(obj["slurm_state"], "active")
        self.assertEqual(Path(self.m.SLURM_CONF).read_text(), "ClusterName=t\n")
        self.assertIn("ConstrainDevices=yes",
                      Path(self.m.CGROUP_CONF).read_text())
        self.assertEqual(Path(self.m.MUNGE_KEY).read_bytes(), b"key")
        self.assertEqual(Path(self.m.MUNGE_KEY).stat().st_mode & 0o777, 0o400)
        chowned = [tuple(c.args) for c in chown.call_args_list]
        self.assertIn((self.m.SLURM_STATE_DIR, "slurm", "slurm"), chowned)
        self.assertIn((self.m.SLURM_LOG_DIR, "slurm", "slurm"), chowned)

    def test_cancel_kills_slurm_name_and_tmux_session(self):
        self.m._cancel_job("0", "nubjob-hj-batch", "hj-batch")
        self.assertTrue(any(c[:2] == ["scancel", "--jobname=nub-hj-batch"]
                            for c in self.calls))
        self.assertTrue(any(c[:2] == ["tmux", "kill-session"]
                            for c in self.calls))


if __name__ == "__main__":
    unittest.main()
