"""llama.cpp CUDA images: the weekly bench uses our weekly mirrors, and Spark mirrors the CUDA 13 build."""

import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "bench-batch.py"
SPEC = importlib.util.spec_from_file_location("bench_batch_cuda_images", SCRIPT)
assert SPEC and SPEC.loader
bench_batch = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = bench_batch
SPEC.loader.exec_module(bench_batch)

REGISTRY = yaml.safe_load((ROOT / "bench" / "registry.yaml").read_text())
DAILY = (ROOT / "dockerfiles" / "daily.sh").read_text()
WORKFLOW = (ROOT / ".github" / "workflows" / "nightly-build.yml").read_text()


def meta(profile: str) -> dict:
    return json.loads((ROOT / "dockerfiles" / profile / "meta.json").read_text())


class CudaImageTests(unittest.TestCase):
    def test_default_images_are_refreshed_by_every_run(self):
        # ensure_image only pulls again for :latest; any other mutable tag stays at the first copy a host pulled.
        for slug, host in bench_batch.HOSTS.items():
            for backend, image in host["backends"].items():
                self.assertTrue(image.endswith(":latest"), f"{slug}/{backend}: {image}")

    def test_weekly_llama_cuda_units_use_the_weekly_mirror(self):
        expected = {
            "dgx-spark-01": "ghcr.io/inferstation/llama-cuda-spark:latest",
            "rtx-4090-sh": "ghcr.io/inferstation/llama-cuda-4090:latest",
        }
        seen = set()
        for run in bench_batch.expand_weekly_runs(REGISTRY["runs"]):
            if run.get("backend", "cuda") != "cuda" or run["host"] not in expected:
                continue
            host_cfg = dict(bench_batch.HOSTS[run["host"]], slug=run["host"])
            image = bench_batch.resolve_image(run, host_cfg, "cuda", None)
            self.assertEqual(image, expected[run["host"]], f"{run['model']}:{run['quant']}")
            seen.add(run["host"])
        self.assertEqual(seen, set(expected))

    def test_spark_mirrors_the_cuda13_build_and_4090_the_cuda12_build(self):
        source = re.search(r'^SPARK_LLAMA_CUDA_IMAGE="([^"]+)"$', DAILY, re.M)
        assert source
        self.assertEqual(source.group(1), "ghcr.io/ggml-org/llama.cpp:server-cuda13")
        self.assertEqual(meta("llama-cuda-spark")["source_image"], source.group(1))
        self.assertEqual(DAILY.count('mirror_pkg llama-cuda-spark "$SPARK_LLAMA_CUDA_IMAGE"'), 2)

        image_4090 = "ghcr.io/ggml-org/llama.cpp:server-cuda"
        self.assertEqual(meta("llama-cuda-4090")["source_image"], image_4090)
        self.assertRegex(DAILY, rf"mirror_pkg\s+llama-cuda-4090 {re.escape(image_4090)} &")

    def test_spark_llama_cuda_can_be_republished_alone(self):
        track = DAILY.split("\n  spark-llama-cuda)\n", 1)[1].split(";;", 1)[0]
        self.assertEqual(track.count("run_one"), 1)
        self.assertIn("          - spark-llama-cuda\n", WORKFLOW)
        self.assertIn("inputs.tracks == 'spark-llama-cuda'", WORKFLOW)
        self.assertIn("spark-llama-cuda) repos=(llama-cuda-spark)", WORKFLOW)
        spark_job = WORKFLOW.split("  build-spark:", 1)[1].split("\n  verify-halo-runtime:", 1)[0]
        self.assertIn('"$TRACKS" == spark-*', spark_job)
        self.assertIn('./daily.sh "$TRACKS"', spark_job)


if __name__ == "__main__":
    unittest.main()
