import importlib.util
import json
import platform
import shlex
import socket
import subprocess
import sys
import tempfile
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
        self.assertIn("not enough disk", inner)
        self.assertIn(f"exit {bench_batch.DISK_FULL_EXIT}", inner)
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
            mock.patch.object(bench_batch, "require_idle_gpus"),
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

    def test_only_the_r9700_rocm_server_gets_a_numa_policy(self):
        launches, _ = self.run_unit([])
        self.assertIn("--security-opt seccomp=unconfined", launches[0])  # or Docker blocks set_mempolicy
        inner = shlex.split(launches[0])[-1]
        self.assertIn(f'exec {bench_batch.NUMA_BIND_ALL_EXEC}"$server_bin" -m /models/m-Q8_0.gguf', inner)
        for entry in (
            dict(self.ENTRY, backend="vulkan"),
            dict(self.ENTRY, host="ryzen-ai-max-395-03"),
        ):
            launches, _ = self.run_unit([], entry=entry)
            self.assertIn('exec "$server_bin" -m /models/m-Q8_0.gguf', shlex.split(launches[0])[-1])

    @unittest.skipUnless(sys.platform == "linux" and platform.machine() == "x86_64", "x86-64 system call number")
    def test_numa_policy_is_set_and_arguments_pass_through(self):
        def run(program):
            return subprocess.run(
                ["bash", "-c", f"exec {bench_batch.NUMA_BIND_ALL_EXEC}{program}"], capture_output=True, text=True
            )

        maps = run("cat /proc/self/numa_maps")
        if maps.stderr in ("set_mempolicy: Operation not permitted\n", "set_mempolicy: Function not implemented\n"):
            self.skipTest(maps.stderr.strip())
        self.assertEqual(maps.returncode, 0, maps.stderr)
        self.assertEqual({line.split()[1].split(":")[0] for line in maps.stdout.splitlines()}, {"bind"})
        self.assertEqual(run("printf '[%s]' -m '/models/a b.gguf' -e").stdout, "[-m][/models/a b.gguf][-e]")
        self.assertNotEqual(run("/no/such/file").returncode, 0)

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


def completed(stdout=""):
    return subprocess.CompletedProcess("", 0, stdout, "")


class HostGuardTests(unittest.TestCase):
    @staticmethod
    def docker(listed_after_removal, removal=None):
        """Fake docker: `ps -a` answers from the list in turn, `rm -f` returns or raises `removal`."""
        listed = list(listed_after_removal)

        def run(command, **_kwargs):
            if " ps -a " in command:
                return completed("4f1c\n" if listed.pop(0) else "")
            if removal:
                raise removal
            return completed()

        return mock.patch.object(bench_batch.subprocess, "run", side_effect=run)

    def test_container_that_survives_removal_makes_the_host_unusable(self):
        waits = []
        with self.docker([True, True, True]) as run:
            with self.assertRaisesRegex(bench_batch.HostUnusable, "cannot be removed"):
                bench_batch.remove_container("inferstation-bench-x-1-2", sleeper=waits.append)
        self.assertEqual(run.call_count, 6)  # three removals, each followed by a listing
        self.assertEqual(len(waits), 2)

    def test_container_removed_normally_or_on_a_later_attempt(self):
        with self.docker([False]) as run:
            bench_batch.remove_container("inferstation-bench-x-1-2", sleeper=lambda _: None)
        self.assertEqual(run.call_count, 2)
        with self.docker([True, False]) as run:
            bench_batch.remove_container("inferstation-bench-x-1-2", sleeper=lambda _: None)
        self.assertEqual(run.call_count, 4)

    def test_removal_that_hangs_is_treated_like_one_that_fails(self):
        hang = subprocess.TimeoutExpired("docker rm -f", 180)
        with self.docker([True, True, True], removal=hang):
            with self.assertRaises(bench_batch.HostUnusable):
                bench_batch.remove_container("inferstation-bench-x-1-2", sleeper=lambda _: None)

    def test_leftover_containers_exclude_those_of_a_live_batch(self):
        listing = completed(
            "inferstation-bench-host-model-q4-111-18000\n"
            "inferstation-bench-host-model-q4-222-18001\n"
            "someone-elses-container\n"
        )
        with mock.patch.object(bench_batch.subprocess, "run", return_value=listing), mock.patch.object(
            bench_batch, "bench_driver_alive", side_effect=lambda pid: pid == 222
        ):
            self.assertEqual(
                bench_batch.stale_bench_containers(), ["inferstation-bench-host-model-q4-111-18000"]
            )

    def test_preflight_stops_on_a_full_disk(self):
        with mock.patch.object(bench_batch, "stale_bench_containers", return_value=[]), mock.patch.object(
            bench_batch, "host_free_gib", return_value=3.0
        ):
            with self.assertRaisesRegex(bench_batch.HostUnusable, "3 GiB free"):
                bench_batch.preflight_host({"slug": "h", "models_root": "/models"})
        with mock.patch.object(bench_batch, "stale_bench_containers", return_value=[]), mock.patch.object(
            bench_batch, "host_free_gib", return_value=None
        ):
            bench_batch.preflight_host({"slug": "h", "models_root": "/models"})  # unknown is not a failure

    def test_snapshot_download_is_refused_when_the_disk_cannot_hold_it(self):
        host = {"slug": "test", "models_root": "/models"}
        model = {"params_b": 35, "quants": {"BF16": {"format": "hf-snapshot", "hf_repo": "owner/model"}}}
        with mock.patch.object(bench_batch, "host_test", return_value=False), mock.patch.object(
            bench_batch, "host_free_gib", return_value=60.0
        ), mock.patch.object(bench_batch, "sh", return_value="") as shell, mock.patch.object(
            bench_batch, "retry_command"
        ) as download:
            with self.assertRaisesRegex(bench_batch.DiskFull, "need about 80 GiB, have 60 GiB"):
                bench_batch.ensure_model(host, "model", model, "BF16")
        download.assert_not_called()
        shell.assert_not_called()

    def test_cleanup_removes_what_an_interrupted_download_left(self):
        host = {"slug": "test", "models_root": "/models"}
        gguf = {"host_dir": "m", "quants": {"Q4": {"filename": "m.gguf"}}}
        snapshot = {"host_dir": "m", "quants": {"BF16": {"format": "hf-snapshot", "hf_repo": "o/m"}}}
        with mock.patch.object(bench_batch, "host_any_exists", return_value=True) as exists, mock.patch.object(
            bench_batch, "sh", return_value=""
        ) as shell:
            bench_batch.cleanup_model(host, "m", gguf, "Q4")
            bench_batch.cleanup_model(host, "m", snapshot, "BF16")
        self.assertIn("/models/m/m.gguf.partial", exists.call_args_list[0].args[0])
        self.assertIn("/hostfs/models/m/m.gguf.partial", shell.call_args_list[0].args[0])
        self.assertIn("/hostfs/models/m-BF16.partial", shell.call_args_list[1].args[0])
        self.assertIn("/hostfs/models/m-BF16.download.tar", shell.call_args_list[1].args[0])

    def test_only_the_gpus_of_the_unit_are_checked(self):
        used = [57, 57, 26800, 3000, 57, 57, 57, 57]
        with mock.patch.dict(bench_batch.os.environ, {"BENCH_GPU_DEVICE": ""}), mock.patch.object(
            bench_batch, "amd_gpu_memory_mib", return_value=used
        ):
            self.assertEqual(bench_batch.gpu_memory_in_use("radeon-r9700-sh", 1), [("3", 3000)])
            self.assertEqual(bench_batch.gpu_memory_in_use("radeon-r9700-sh", 2), [("3", 3000), ("2", 26800)])
            self.assertEqual(bench_batch.gpu_memory_in_use("rtx-4090-sh", 1), [])
        with mock.patch.object(bench_batch, "amd_gpu_memory_mib", return_value=[217]):
            self.assertEqual(bench_batch.gpu_memory_in_use("ryzen-ai-max-395-03", 1), [("0", 217)])

    def test_busy_gpu_waits_within_the_batch_budget_then_fails_fast(self):
        waits = []
        with mock.patch.object(bench_batch, "_GPU_WAIT_LEFT_S", 60), mock.patch.object(
            bench_batch, "gpu_memory_in_use", return_value=[("3", 26800)]
        ) as probe:
            with self.assertRaisesRegex(bench_batch.GpuBusy, "GPU 3: 26800 MiB"):
                bench_batch.require_idle_gpus("radeon-r9700-sh", 1, sleeper=waits.append)
            self.assertEqual(waits, [15, 15, 15, 15])
            # The budget is spent: the next unit fails without waiting again.
            with self.assertRaises(bench_batch.GpuBusy):
                bench_batch.require_idle_gpus("radeon-r9700-sh", 1, sleeper=waits.append)
            self.assertEqual(waits, [15, 15, 15, 15])
            self.assertEqual(probe.call_count, 6)

    def test_gpu_that_frees_up_while_waiting_is_used(self):
        waits = []
        with mock.patch.object(bench_batch, "_GPU_WAIT_LEFT_S", 600), mock.patch.object(
            bench_batch, "gpu_memory_in_use", side_effect=[[("0", 9000)], [("0", 217)]]
        ):
            bench_batch.require_idle_gpus("ryzen-ai-max-395-03", 1, sleeper=waits.append)
            self.assertEqual(bench_batch._GPU_WAIT_LEFT_S, 585)
        self.assertEqual(waits, [15])

    def test_gpu_check_can_be_disabled(self):
        with mock.patch.object(bench_batch, "GPU_IDLE_MAX_MIB", 0), mock.patch.object(
            bench_batch, "gpu_memory_in_use"
        ) as probe:
            bench_batch.require_idle_gpus("radeon-r9700-sh", 1)
        probe.assert_not_called()

    def test_host_level_failures_are_not_retried(self):
        for error in (
            bench_batch.HostUnusable("container cannot be removed"),
            bench_batch.GpuBusy("GPU in use by another process"),
            bench_batch.DiskFull("not enough disk"),
            subprocess.CalledProcessError(bench_batch.DISK_FULL_EXIT, "docker run curlimages/curl:8.10.1"),
        ):
            self.assertFalse(bench_batch.retryable_run_failure(error), str(error))


class FailureReportTests(unittest.TestCase):
    RUN = {"host": "radeon-r9700-sh", "model": "m", "quant": "Q4", "backend": "rocm", "npl": 4}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for patch in (
            mock.patch.object(bench_batch, "FAILURES_DIR", Path(self.tmp.name)),
            mock.patch.dict(bench_batch.os.environ, {"BENCH_RUN_DATE": "2026-12-19", "GITHUB_RUN_ID": ""}),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.path = Path(self.tmp.name) / "2026-12-19" / "radeon-r9700-sh.json"

    def test_kinds(self):
        cases = {
            "gpu-busy": bench_batch.GpuBusy("GPU in use"),
            "host-unusable": bench_batch.HostUnusable("stuck"),
            "disk": subprocess.CalledProcessError(bench_batch.DISK_FULL_EXIT, "docker run curlimages/curl:8.10.1"),
            "download": subprocess.CalledProcessError(1, "docker run curlimages/curl:8.10.1 sh -c ..."),
            "image-pull": subprocess.CalledProcessError(1, "docker pull ghcr.io/example/image:latest"),
            "gpu-oom": RuntimeError("server container exited before health check passed\ncudaMalloc failed: out of memory"),
            "server-exited": RuntimeError("server container exited before health check passed\nunknown model architecture"),
            "server-timeout": RuntimeError("server health timeout after 1800s; last=HTTP 0"),
            "client": RuntimeError("serve-stream failed: completed=27/32, errors=['timed out']"),
            "other": ValueError("something else"),
        }
        for kind, error in cases.items():
            self.assertEqual(bench_batch.failure_kind(error), kind)

    def test_reason_is_safe_for_a_public_repository(self):
        command = (
            "docker run -v /home/someone/models:/dst curlimages/curl:8.10.1 sh -c "
            "'curl -o x http://10.1.2.3/inferstation-models/M.gguf'"
        )
        self.assertEqual(
            bench_batch.public_reason(subprocess.CalledProcessError(1, command)), "command exited with status 1"
        )
        logs = (
            "server container exited before health check passed\n"
            "0.00.027.848 I srv  load_model: loading model '/home/someone/models/M.gguf'\n"
            "0.01.100.000 E fetch http://10.1.2.3/inferstation-models/M.gguf failed, token hf_abcdefgh12345678 "
            "see https://huggingface.co/owner/model\n"
            "0.01.200.000 I srv  exiting\n"
        )
        reason = bench_batch.public_reason(RuntimeError(logs))
        self.assertTrue(reason.startswith("server container exited before health check passed | E fetch <url> failed"))
        self.assertIn("https://huggingface.co/owner/model", reason)
        for secret in ("10.1.2.3", "inferstation-models", "hf_abcdefgh12345678", "someone"):
            self.assertNotIn(secret, reason)
        self.assertLessEqual(len(bench_batch.public_reason(RuntimeError("x" * 5000))), 300)

    def test_report_tracks_reruns(self):
        other = dict(self.RUN, quant="Q8")
        busy = bench_batch.GpuBusy("GPU in use by another process (GPU 3: 26800 MiB)")
        written = bench_batch.write_failure_reports(
            [self.RUN, other], [(self.RUN, busy, "t1"), (other, busy, "t1")]
        )
        self.assertEqual(written, [self.path])
        report = json.loads(self.path.read_text())
        self.assertEqual([f["quant"] for f in report["failures"]], ["Q4", "Q8"])
        self.assertEqual(report["failures"][0]["kind"], "gpu-busy")
        self.assertEqual(report["failures"][0]["concurrency"], [4])

        # A later batch retries only Q4 and it succeeds: Q4 leaves the report, Q8 stays.
        bench_batch.write_failure_reports([self.RUN], [])
        report = json.loads(self.path.read_text())
        self.assertEqual([f["quant"] for f in report["failures"]], ["Q8"])

        # Q8 fails again for another reason: its entry is replaced, not duplicated.
        bench_batch.write_failure_reports([other], [(other, RuntimeError("server health timeout after 1800s"), "t3")])
        report = json.loads(self.path.read_text())
        self.assertEqual([(f["quant"], f["kind"], f["at"]) for f in report["failures"]], [("Q8", "server-timeout", "t3")])

    def test_no_report_is_created_for_a_clean_batch(self):
        self.assertEqual(bench_batch.write_failure_reports([self.RUN], []), [])
        self.assertFalse(self.path.exists())

    def test_abort_is_recorded_and_cleared_by_the_next_batch(self):
        aborted = {"host": "radeon-r9700-sh", "kind": "host-unusable", "reason": "stuck", "at": "t", "not_run": 7}
        bench_batch.write_failure_reports([], [], aborted)
        self.assertEqual(json.loads(self.path.read_text())["aborted"]["not_run"], 7)
        bench_batch.write_failure_reports([self.RUN], [])
        self.assertNotIn("aborted", json.loads(self.path.read_text()))


class BatchAbortTests(unittest.TestCase):
    RUNS = [
        {"host": "ryzen-ai-max-395-03", "model": "m", "quant": q, "backend": "vulkan", "npl": 1}
        for q in ("Q2", "Q4", "Q8")
    ]

    def run_main(self, outcomes, preflight=None, argv_override=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        registry = {"runs": self.RUNS, "models": {"m": {"quants": {}}}}
        unit = mock.Mock(side_effect=outcomes)
        patches = [] if argv_override else [
            mock.patch.object(sys, "argv", ["bench-batch.py", "--skip-push", "--skip-push-site", "--keep-models"]),
        ]
        patches += [
            mock.patch.dict(bench_batch.os.environ, {"BENCH_RUN_DATE": "2026-12-19", "GITHUB_ACTIONS": ""}),
            mock.patch.object(bench_batch.yaml, "safe_load", return_value=registry),
            mock.patch.object(bench_batch, "expand_weekly_runs", side_effect=lambda runs: list(runs)),
            mock.patch.object(bench_batch, "FAILURES_DIR", Path(tmp.name)),
            mock.patch.object(bench_batch, "preflight_host", side_effect=preflight),
            mock.patch.object(bench_batch, "run_one_with_retries", unit),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        code = bench_batch.main()
        report_path = Path(tmp.name) / "2026-12-19" / "ryzen-ai-max-395-03.json"
        return code, unit, json.loads(report_path.read_text()) if report_path.exists() else None

    def test_unremovable_container_stops_the_batch(self):
        stuck = bench_batch.HostUnusable("container x cannot be removed")
        code, unit, report = self.run_main([[Path("r.json")], stuck, AssertionError("must not run")])
        self.assertEqual(code, 3)
        self.assertEqual(unit.call_count, 2)
        self.assertEqual([f["quant"] for f in report["failures"]], ["Q4"])
        self.assertEqual(report["aborted"]["kind"], "host-unusable")
        self.assertEqual(report["aborted"]["not_run"], 1)

    def test_ordinary_failure_is_recorded_and_the_batch_goes_on(self):
        busy = bench_batch.GpuBusy("GPU in use by another process")
        code, unit, report = self.run_main([[Path("r.json")], busy, [Path("r.json")]])
        self.assertEqual(code, 1)
        self.assertEqual(unit.call_count, 3)
        self.assertEqual([(f["quant"], f["kind"]) for f in report["failures"]], [("Q4", "gpu-busy")])
        self.assertNotIn("aborted", report)

    def test_failed_push_of_the_failure_report_does_not_end_the_batch(self):
        busy = bench_batch.GpuBusy("GPU in use by another process")
        pushes = []

        def push(paths, entry, message=None):
            pushes.append(message)
            raise RuntimeError("failed to push benchmark result after 6 attempts: git pull --rebase rc=1")

        with mock.patch.object(sys, "argv", ["bench-batch.py", "--push-batch-size=1", "--skip-push-site", "--keep-models"]), \
                mock.patch.object(bench_batch, "git_commit_push", side_effect=push):
            code, unit, report = self.run_main([busy, busy, [Path("r.json")]], argv_override=True)
        self.assertEqual(unit.call_count, 3)  # all units ran although every push failed
        self.assertEqual(code, 1)
        self.assertTrue(pushes)

    def test_failed_preflight_runs_nothing(self):
        code, unit, report = self.run_main([], preflight=bench_batch.HostUnusable("only 3 GiB free for models"))
        self.assertEqual(code, 3)
        unit.assert_not_called()
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["aborted"]["not_run"], 3)


if __name__ == "__main__":
    unittest.main()