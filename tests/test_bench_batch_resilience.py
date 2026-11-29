import importlib.util
import shlex
import socket
import subprocess
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "scripts" / "bench-batch.py"
SPEC = importlib.util.spec_from_file_location("bench_batch", SCRIPT)
assert SPEC and SPEC.loader
bench_batch = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = bench_batch
SPEC.loader.exec_module(bench_batch)


class RetryTests(unittest.TestCase):
    def test_default_request_timeout_covers_historical_slow_c32(self):
        source = SCRIPT.read_text()
        self.assertIn(
            'os.environ.get("BENCH_REQUEST_TIMEOUT", "3600")', source
        )

    def test_retry_command_retries_then_succeeds(self):
        failure = subprocess.CalledProcessError(1, "docker pull image")
        with mock.patch.object(
            bench_batch, "sh", side_effect=[failure, "ok"]
        ) as run:
            delays = []
            result = bench_batch.retry_command(
                "docker pull image",
                attempts=2,
                label="pull",
                sleeper=delays.append,
            )
        self.assertEqual(result, "ok")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(delays, [bench_batch.RETRY_DELAY_SECONDS])

    def test_retry_command_uses_redacted_display(self):
        with mock.patch.object(bench_batch, "sh", return_value="ok") as run:
            bench_batch.retry_command(
                "docker run -e HF_TOKEN=secret-token image",
                attempts=1,
                label="snapshot",
                display_cmd="docker run -e HF_TOKEN=<redacted> image",
            )
        self.assertEqual(
            run.call_args.kwargs["display_cmd"],
            "docker run -e HF_TOKEN=<redacted> image",
        )

    def test_transient_unit_failure_restarts_once(self):
        calls = []

        def runner(*args):
            calls.append(args)
            if len(calls) == 1:
                raise RuntimeError(
                    "serve-stream failed: completed=27/32, errors=['timed out']"
                )
            return [Path("result.json")]

        delays = []
        result = bench_batch.run_one_with_retries(
            {"host": "test"},
            {},
            None,
            runner=runner,
            attempts=2,
            sleeper=delays.append,
        )
        self.assertEqual(result, [Path("result.json")])
        self.assertEqual(len(calls), 2)
        self.assertEqual(delays, [bench_batch.RETRY_DELAY_SECONDS])

    def test_deterministic_unit_failure_is_not_retried(self):
        calls = []

        def runner(*args):
            calls.append(args)
            raise RuntimeError("invalid model configuration")

        with self.assertRaisesRegex(RuntimeError, "invalid model configuration"):
            bench_batch.run_one_with_retries(
                {"host": "test"},
                {},
                None,
                runner=runner,
                attempts=2,
                sleeper=lambda _: None,
            )
        self.assertEqual(len(calls), 1)

    def test_download_and_pull_commands_are_retryable(self):
        for command in (
            "docker pull ghcr.io/example/image:latest",
            "docker run curlimages/curl:8.10.1",
            "docker run python:3.11-slim hf download owner/model",
        ):
            error = subprocess.CalledProcessError(1, command)
            self.assertTrue(bench_batch.retryable_run_failure(error), command)
        for error in (
            socket.timeout("timed out"),
            TimeoutError("read operation timed out"),
            urllib.error.URLError(socket.timeout("timed out")),
            RuntimeError("server health timeout after 1800s"),
        ):
            self.assertTrue(bench_batch.retryable_run_failure(error), str(error))

    RENDER = [f"/dev/dri/renderD{n}" for n in (130, 131, 129, 128, 134, 135, 133, 132)]

    def test_rocm_gpu_device_list_is_pinned(self):
        docker_extra = "--device=/dev/kfd --device=/dev/dri --shm-size 16g"
        with mock.patch.dict(
            bench_batch.os.environ,
            {"BENCH_GPU_DEVICE": "2,3,5,6"},
        ), mock.patch.object(bench_batch, "host_render_nodes", return_value=self.RENDER):
            result = bench_batch.apply_gpu_device(docker_extra, "radeon-r9700-sh", 4)
            single = bench_batch.apply_gpu_device(docker_extra, "radeon-r9700-sh", 1)
        self.assertEqual(
            result,
            "--device=/dev/kfd --device=/dev/dri/renderD129 --device=/dev/dri/renderD128 "
            "--device=/dev/dri/renderD135 --device=/dev/dri/renderD133 --shm-size 16g",
        )
        self.assertEqual(single, "--device=/dev/kfd --device=/dev/dri/renderD129 --shm-size 16g")

    def test_multi_gpu_hosts_pin_exactly_tp_gpus(self):
        rocm = "--device=/dev/kfd --device=/dev/dri --group-add video"
        vulkan = "--device=/dev/dri --group-add video"
        with mock.patch.dict(bench_batch.os.environ, {"BENCH_GPU_DEVICE": ""}), \
                mock.patch.object(bench_batch, "host_render_nodes", return_value=self.RENDER):
            for tp, nodes in ((1, (128,)), (2, (128, 129))):
                want = " ".join(f"--device=/dev/dri/renderD{n}" for n in nodes)
                r = bench_batch.apply_gpu_device(rocm, "radeon-r9700-sh", tp)
                self.assertEqual(r, f"--device=/dev/kfd {want} --group-add video")
                v = bench_batch.apply_gpu_device(vulkan, "radeon-r9700-sh", tp)
                self.assertEqual(v, f"{want} --group-add video")
            with self.assertRaisesRegex(ValueError, "fewer than tp=4"):
                bench_batch.apply_gpu_device(rocm, "radeon-r9700-sh", 4)
            self.assertIn(
                "--gpus '\"device=0\"'",
                bench_batch.apply_gpu_device("--gpus all", "rtx-4090-sh", 1),
            )
            self.assertEqual(
                bench_batch.apply_gpu_device(
                    "--device nvidia.com/gpu=all -e X=1", "rtx-4090-sh", 2
                ),
                "--device nvidia.com/gpu=0 --device nvidia.com/gpu=1 -e X=1",
            )
            self.assertEqual(bench_batch.apply_gpu_device(vulkan, "ryzen-ai-max-395-03", 1), vulkan)

    def test_gpu_device_list_shorter_than_tp_is_rejected(self):
        with mock.patch.dict(bench_batch.os.environ, {"BENCH_GPU_DEVICE": "5"}):
            with self.assertRaisesRegex(ValueError, "fewer than tp=2"):
                bench_batch.apply_gpu_device("--device=/dev/kfd", "radeon-r9700-sh", 2)

    def test_cpu_fallback_fails_unit(self):
        logs = subprocess.CompletedProcess("", 0, "warning: no usable GPU found, --gpu-layers option will be ignored\n", "")
        with mock.patch.object(bench_batch.subprocess, "run", return_value=logs):
            with self.assertRaisesRegex(RuntimeError, "no GPU"):
                bench_batch.assert_llama_on_gpu("c")
        self.assertFalse(bench_batch.retryable_run_failure(RuntimeError("llama-server has no GPU")))
        for key in (("radeon-r9700-sh", "vulkan"), ("ryzen-ai-max-395-03", "vulkan")):
            self.assertIn("icd.d/radeon_icd.json", bench_batch.WEEKLY_DOCKER_EXTRA[key])

    def test_min_tp_fit_uses_fewest_gpus(self):
        gib = 2**30
        self.assertEqual(bench_batch.min_tp_fit("radeon-r9700-sh", 25 * gib), 1)
        self.assertEqual(bench_batch.min_tp_fit("radeon-r9700-sh", 34 * gib), 2)
        self.assertEqual(bench_batch.min_tp_fit("radeon-r9700-sh", 64 * gib), 4)
        self.assertEqual(bench_batch.min_tp_fit("rtx-4090-sh", 35 * gib), 1)
        self.assertEqual(bench_batch.min_tp_fit("dgx-spark-01", 99 * gib), 1)

    def test_gpu_device_list_rejects_duplicates(self):
        with mock.patch.dict(
            bench_batch.os.environ,
            {"BENCH_GPU_DEVICE": "2,3,2"},
        ):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                bench_batch.apply_gpu_device("--device=/dev/kfd", "radeon-r9700-sh", 1)

    def test_gpu_memory_utilization_override(self):
        with mock.patch.dict(
            bench_batch.os.environ,
            {"BENCH_GPU_MEMORY_UTILIZATION": "0.75"},
        ):
            result = bench_batch.resolve_gpu_memory_utilization({})
        self.assertEqual(result, 0.75)

    def test_gpu_memory_utilization_rejects_invalid_value(self):
        with mock.patch.dict(
            bench_batch.os.environ,
            {"BENCH_GPU_MEMORY_UTILIZATION": "1.1"},
        ):
            with self.assertRaisesRegex(ValueError, "must be in"):
                bench_batch.resolve_gpu_memory_utilization({})

    def test_gguf_download_is_resumable_and_shell_is_valid(self):
        host = {"slug": "test", "models_root": "/models"}
        model = {
            "host_dir": "model",
            "quants": {
                "Q4": {
                    "filename": "model.gguf",
                    "hf_repo": "owner/model",
                }
            },
        }
        completed = subprocess.CompletedProcess("download", 0)
        with mock.patch.object(
            bench_batch, "HF_TOKEN", "secret-token"
        ), mock.patch.object(bench_batch, "host_test", return_value=False), mock.patch.object(
            bench_batch, "sh", return_value=""
        ), mock.patch.object(bench_batch.subprocess, "run", return_value=completed) as run:
            path = bench_batch.ensure_model(host, "model", model, "Q4")

        self.assertEqual(path, "/models/model/model.gguf")
        command = run.call_args.args[0]
        self.assertNotIn("secret-token", command)
        self.assertIn("-e HF_TOKEN ", command)
        argv = shlex.split(command)
        inner = argv[-1]
        self.assertIn("--continue-at -", inner)
        self.assertIn("model.gguf.partial", inner)
        self.assertIn("missing content length", inner)
        subprocess.run(["sh", "-n", "-c", inner], check=True)

    def test_snapshot_download_is_staged_and_token_is_redacted(self):
        host = {"slug": "test", "models_root": "/models"}
        model = {
            "host_dir": "model",
            "quants": {
                "BF16": {
                    "format": "hf-snapshot",
                    "hf_repo": "owner/model",
                }
            },
        }
        with mock.patch.object(
            bench_batch, "HF_TOKEN", "secret-token"
        ), mock.patch.object(
            bench_batch, "host_test", side_effect=[False, True]
        ), mock.patch.object(
            bench_batch, "sh", return_value=""
        ) as shell, mock.patch.object(
            bench_batch, "retry_command", return_value=""
        ) as retry:
            path = bench_batch.ensure_model(host, "model", model, "BF16")

        self.assertEqual(path, "/models/model-BF16")
        retry_kwargs = retry.call_args.kwargs
        self.assertNotIn("secret-token", retry.call_args.args[0])
        self.assertIn("-e HF_TOKEN ", retry.call_args.args[0])
        self.assertNotIn("secret-token", retry_kwargs["display_cmd"])
        self.assertIn("HF_TOKEN=<redacted>", retry_kwargs["display_cmd"])
        self.assertIn("/models/model-BF16.partial:/dst", retry.call_args.args[0])
        final_command = shell.call_args_list[-1].args[0]
        self.assertIn(
            "mv /hostfs/models/model-BF16.partial /hostfs/models/model-BF16",
            final_command,
        )

    def test_archive_download_cleans_partial_extract_directory(self):
        host = {"slug": "test", "models_root": "/models"}
        model = {
            "host_dir": "model",
            "quants": {
                "BF16": {
                    "format": "hf-snapshot",
                    "archive_url": "https://example.invalid/model.tar",
                    "archive_sha256": "a" * 64,
                }
            },
        }
        with mock.patch.object(
            bench_batch, "host_test", return_value=False
        ), mock.patch.object(bench_batch, "sh", return_value="") as shell:
            bench_batch.ensure_model(host, "model", model, "BF16")

        script = shell.call_args.args[0]
        self.assertIn("trap 'rm -rf /models/model-BF16.partial' EXIT", script)
        subprocess.run(["sh", "-n", "-c", script], check=True)


class LlamaGpuGrowthTests(unittest.TestCase):
    RENDER = [f"/dev/dri/renderD{n}" for n in (130, 131, 129, 128, 134, 135, 133, 132)]
    ENTRY = {"host": "radeon-r9700-sh", "model": "m", "quant": "Q8_0", "backend": "rocm", "npl": 32}

    def run_unit(self, health_errors, entry=None):
        launches, records = [], []

        def shell(command, **_kwargs):
            if " run -d " in command:
                launches.append(command)
            return ""

        health = mock.Mock(side_effect=list(health_errors) + [None])
        patches = [
            mock.patch.dict(bench_batch.os.environ, {"BENCH_GPU_DEVICE": ""}),
            mock.patch.object(bench_batch, "host_render_nodes", return_value=self.RENDER),
            mock.patch.object(bench_batch, "ensure_model", return_value="/models/m/m-Q8_0.gguf"),
            mock.patch.object(bench_batch, "host_readlink", return_value="/models/m/m-Q8_0.gguf"),
            mock.patch.object(bench_batch, "host_file_size", return_value=26 * 2**30),
            mock.patch.object(bench_batch, "resolve_image", return_value="img"),
            mock.patch.object(bench_batch, "ensure_image", return_value="commit"),
            mock.patch.object(bench_batch, "image_digest", return_value="sha256:0"),
            mock.patch.object(bench_batch, "get_free_port", return_value=18000),
            mock.patch.object(bench_batch, "sh", side_effect=shell),
            mock.patch.object(bench_batch, "wait_health", health),
            mock.patch.object(bench_batch, "assert_llama_on_gpu"),
            mock.patch.object(bench_batch, "run_serve_client", return_value={}),
            mock.patch.object(
                bench_batch, "write_serve_record",
                side_effect=lambda unit, *_a: records.append(unit) or Path("r.json"),
            ),
            mock.patch.object(
                bench_batch.subprocess, "run", return_value=subprocess.CompletedProcess("", 0, "", "")
            ),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        bench_batch.run_one(entry or dict(self.ENTRY), {"m": {}}, None)
        return launches, records

    def test_kv_cache_oom_on_one_gpu_retries_on_two(self):
        oom = RuntimeError(
            "server container exited before health check passed\n"
            "allocating 9600.00 MiB on device 0: cudaMalloc failed: out of memory\n"
            "llama_init_from_model: failed to initialize the context: failed to allocate buffer for kv cache"
        )
        launches, records = self.run_unit([oom])
        self.assertEqual(len(launches), 2)
        self.assertIn("--device=/dev/dri/renderD128 --group-add", launches[0])
        self.assertIn("-sm none", launches[0])
        self.assertIn("--device=/dev/dri/renderD128 --device=/dev/dri/renderD129", launches[1])
        self.assertNotIn("-sm none", launches[1])
        self.assertEqual([r["tp"] for r in records], [2])

    def test_weights_not_fitting_means_gpu_is_taken_and_does_not_add_gpus(self):
        oom = RuntimeError(
            "server container exited before health check passed\n"
            "allocating 25600.56 MiB on device 0: cudaMalloc failed: out of memory\n"
            "llama_model_load: error loading model: unable to allocate ROCm0 buffer"
        )
        with self.assertRaisesRegex(RuntimeError, "unable to allocate ROCm0 buffer"):
            self.run_unit([oom])

    def test_other_start_failures_do_not_add_gpus(self):
        with self.assertRaisesRegex(RuntimeError, "unknown model architecture"):
            self.run_unit([RuntimeError("server container exited before health check passed\nunknown model architecture")])
        oom = RuntimeError("server container exited before health check passed\nout of memory")
        with self.assertRaisesRegex(RuntimeError, "out of memory"):
            self.run_unit([oom], entry=dict(self.ENTRY, tp=1))


class SplitGgufAndWeeklyHostTests(unittest.TestCase):
    def test_single_file_gguf_is_one_part(self):
        self.assertEqual(bench_batch.gguf_parts("Model-Q4_K_M.gguf"), ["Model-Q4_K_M.gguf"])

    def test_split_gguf_lists_every_part(self):
        self.assertEqual(
            bench_batch.gguf_parts("Q2/M-Q2-00001-of-00003.gguf"),
            ["Q2/M-Q2-00001-of-00003.gguf", "Q2/M-Q2-00002-of-00003.gguf", "Q2/M-Q2-00003-of-00003.gguf"],
        )

    def test_split_gguf_size_sums_parts(self):
        sizes = {"/m/Q2/M-00001-of-00002.gguf": 3, "/m/Q2/M-00002-of-00002.gguf": 4}
        with mock.patch.object(bench_batch, "host_file_size", side_effect=sizes.__getitem__):
            self.assertEqual(bench_batch.host_model_size("/m/Q2/M-00001-of-00002.gguf"), 7)

    def test_weekly_hosts_limits_expansion(self):
        runs = [
            {"host": "dgx-spark-01", "model": "big", "quant": "Q2", "npls": [1, 4],
             "weekly_hosts": ["ryzen-ai-max-395-03"]},
            {"host": "dgx-spark-01", "model": "small", "quant": "Q4", "npls": [1, 4]},
        ]
        out = bench_batch.expand_weekly_runs(runs)
        hosts = {(r["model"], r["host"]) for r in out}
        self.assertIn(("big", "dgx-spark-01"), hosts)
        self.assertIn(("big", "ryzen-ai-max-395-03"), hosts)
        self.assertNotIn(("big", "rtx-4090-sh"), hosts)
        self.assertNotIn(("big", "radeon-r9700-sh"), hosts)
        self.assertIn(("small", "rtx-4090-sh"), hosts)
        self.assertFalse(any("weekly_hosts" in r for r in out))


if __name__ == "__main__":
    unittest.main()