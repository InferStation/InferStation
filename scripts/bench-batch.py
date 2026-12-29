#!/usr/bin/env python3
"""Drive a batch of online serve-stream benchmarks from bench/registry.yaml.

For each selected (host, model, quant):
  1. Ensure the model artifact exists on the host.
  2. Pull (or reuse) the configured engine container image.
  3. Start an OpenAI-compatible server (`llama-server` or `vllm serve`).
  4. Drive it with the historical streaming client shape: in512/out128.
  5. Convert the output into the InferStation schema and write to
      data/runs/<date>/<host>-<model>-<quant>[-bsN]-<engine>-o128-serve.json.
  6. git add + commit + push the result, one commit per run, so the site
     updates incrementally.

Environment expectations:
  - Runs directly on the benchmark host (no GitHub Actions runner needed).
    The host must have docker + sudo and the appropriate GPU driver.
  - Models live on the host under /home/bench/models/<model_slug>/<file>.

Invoke locally:
    python3 scripts/bench-batch.py [--filter=...] [--skip-push]
Typical wrapper: `scripts/run-all.sh`.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import grp
import http.client
import json
import os
import re
import shlex
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    import yaml  # type: ignore
except ImportError as e:  # pragma: no cover
    print(
        "error: pyyaml is required. Install with `sudo apt-get install -y python3-yaml` "
        "or `pip install pyyaml`.",
        file=sys.stderr,
    )
    raise SystemExit(2) from e


REPO = Path(__file__).resolve().parent.parent
REGISTRY = REPO / "bench" / "registry.yaml"

# Private container registry serving InferStation's official engine images.
# Configured as insecure-registry on every bench host; `docker login` must
# already be cached (credentials are not stored in this repository).
INFER_REGISTRY = os.environ.get("INFER_REGISTRY", "registry.invalid")

# Newer InferStation images are published on GHCR. Keep the old INFER_REGISTRY
# default for legacy entries, but let registry.yaml point runs at GHCR images.
GHCR_REGISTRY = os.environ.get("INFER_GHCR_REGISTRY", "ghcr.io/inferstation")

# Backend metadata. Image is NO LONGER stored here — it is resolved from
# (host, backend) via HOSTS[<slug>]["backends"][<backend>]["image"], and may
# be overridden per-run by a `runs[].image: "<ref>"` field, or globally with
# `--image=<ref>` on the CLI. `docker_extra` describes runtime args common
# to all hosts using that backend.
BACKENDS = {
    "cuda": {
        "engine_slug": "llamacpp-cuda",
        "engine_backend": "CUDA",
        "build_flags": "-DGGML_CUDA=ON",
        "docker_extra": "--gpus all",
        "file_suffix": "llamacpp-cuda",
    },
    "vulkan": {
        "engine_slug": "llamacpp-vulkan",
        "engine_backend": "Vulkan",
        "build_flags": "-DGGML_VULKAN=ON",
        # On DGX Spark / GB10 (arm64), `--gpus all` does NOT bind-mount
        # /proc/driver/nvidia into the container, and the NVIDIA Vulkan ICD's
        # `vk_icdNegotiateLoaderICDInterfaceVersion` fails with -3 because it
        # reads /proc/driver/nvidia/params during init. CDI mode invokes the
        # full nvidia-container-runtime hook which correctly injects procfs.
        # Prereq on host: `sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`.
        # NB: AMD hosts (Halo) ignore the nvidia.* CDI args and use the host
        # mesa-RADV ICD baked into the Vulkan image instead.
        "docker_extra": (
            "--device nvidia.com/gpu=all "
            "-e NVIDIA_DRIVER_CAPABILITIES=compute,utility,graphics"
        ),
        "file_suffix": "llamacpp-vulkan",
    },
    "rocm": {
        "engine_slug": "llamacpp-rocm",
        "engine_backend": "ROCm",
        "build_flags": "-DGGML_HIP=ON",
        # Standard ROCm container access pattern.
        "docker_extra": (
            "--device=/dev/kfd --device=/dev/dri "
            "--group-add video --security-opt seccomp=unconfined"
        ),
        "file_suffix": "llamacpp-rocm",
    },
    # vLLM online serving. Model format: HF safetensors snapshot (not GGUF);
    # quant entry in registry.yaml must set `format: hf-snapshot` + `hf_repo`.
    "vllm": {
        "engine_slug": "vllm",
        "engine_backend": "vLLM",
        "build_flags": "",
        "docker_extra": (
            "--device nvidia.com/gpu=all "
            "--shm-size 16g "
            "--ipc=host"
        ),
        "file_suffix": "vllm",
    },
    "vllm-rocm": {
        "engine_slug": "vllm-rocm",
        "engine_backend": "vLLM-ROCm",
        "build_flags": "",
        "docker_extra": (
            "--device=/dev/kfd --device=/dev/dri "
            "--group-add video --security-opt seccomp=unconfined "
            "--shm-size 16g --ipc=host"
        ),
        "file_suffix": "vllm-rocm",
    },
    # Upstream release images mirrored unmodified by dockerfiles/daily.sh
    # (mirror_release_pkg). See RELEASE_BACKENDS below for how they are skipped
    # when upstream has not published a new release.
    "radiance": {
        "engine_slug": "radiance",
        "engine_backend": "ROCm/HIP",
        "build_flags": "",
        # 2.13.0 and later run as an ordinary user (2.10.1 ran as root). On Halo only the `render` group may open the GPU;
        # without it Radiance falls back to the CPU and stops with "shape this kernel does not serve".
        "docker_extra": (
            "--device=/dev/kfd --device=/dev/dri "
            "--group-add video --group-add render --security-opt seccomp=unconfined "
            "--init --ulimit memlock=-1:-1"
        ),
        "file_suffix": "radiance",
    },
    "strata": {
        "engine_slug": "strata",
        "engine_backend": "ROCm/HIP",
        "build_flags": "",
        "docker_extra": (
            "--device=/dev/kfd --device=/dev/dri "
            "--group-add video --security-opt seccomp=unconfined "
            "--ulimit memlock=-1:-1 --shm-size 2g"
        ),
        "file_suffix": "strata",
    },
}

# Engines benchmarked per upstream RELEASE rather than per week: a unit is
# skipped when a successful record already exists for the image digest that
# `:latest` currently points at (no new release -> nothing to pull or run).
# BENCH_FORCE_RELEASE_RERUN=1 runs them regardless.
RELEASE_BACKENDS = {"radiance", "strata"}
RELEASE_ENGINE_NAMES = {"radiance": "Radiance", "strata": "Strata"}
# Radiance builds its kernels at first load and Strata tunes itself, so both
# need far longer than llama-server before the first token.
RELEASE_READY_TIMEOUT_S = int(os.environ.get("BENCH_RELEASE_READY_TIMEOUT", "7200"))
STRATA_API_KEY = "inferstation-bench"

# hf-mirror.com is faster on most CN networks, but newer huggingface_hub
# (>=1.x) rejects its HEAD responses with FileMetadataError because the
# mirror does not return the required X-Repo-Commit / X-Linked-Etag headers.
# Default to the official hub; HF_TOKEN bumps the rate limit / speed.
HF_ENDPOINT = os.environ.get("HF_ENDPOINT", "https://huggingface.co")
HF_TOKEN = os.environ.get("HF_TOKEN", "")
DOCKER = os.environ.get("BENCH_DOCKER") or (
    "sudo -n docker"
    if subprocess.run("docker version >/dev/null 2>&1", shell=True).returncode != 0
    else "docker"
)
PULL_ATTEMPTS = max(1, int(os.environ.get("BENCH_PULL_ATTEMPTS", "4")))
DOWNLOAD_ATTEMPTS = max(1, int(os.environ.get("BENCH_DOWNLOAD_ATTEMPTS", "4")))
UNIT_ATTEMPTS = max(1, int(os.environ.get("BENCH_UNIT_ATTEMPTS", "2")))
RETRY_DELAY_SECONDS = max(0, int(os.environ.get("BENCH_RETRY_DELAY_SECONDS", "10")))
SERVE_CONCURRENCIES = [1, 4, 16, 32]
SERVE_MAX_CONCURRENCY = max(SERVE_CONCURRENCIES)

# Guards against measuring on a host that cannot give valid numbers.
# Free space that must remain under models_root on top of what a download needs.
MIN_FREE_DISK_GIB = max(0, int(os.environ.get("BENCH_MIN_FREE_DISK_GIB") or "10"))
# A GPU holding more than this before a unit starts is in use by someone else. 0 disables the check.
GPU_IDLE_MAX_MIB = int(os.environ.get("BENCH_GPU_IDLE_MAX_MIB") or "2048")
# How long one batch may wait, in total, for busy GPUs before it starts failing units.
GPU_IDLE_WAIT_S = max(0, int(os.environ.get("BENCH_GPU_IDLE_WAIT_S") or "21600"))
CONTAINER_REMOVE_TIMEOUT_S = max(1, int(os.environ.get("BENCH_CONTAINER_REMOVE_TIMEOUT", "180")))
BENCH_CONTAINER_PREFIX = "inferstation-bench-"
# Exit status of the download script when the target filesystem cannot hold the file.
DISK_FULL_EXIT = 75
# Units that failed, one file per (run date, result host). Outside data/runs so the site ignores it.
FAILURES_DIR = REPO / "data" / "failures"


class HostUnusable(Exception):
    """The host cannot give valid numbers any more; the whole batch must stop."""


class GpuBusy(RuntimeError):
    """Another process is using the GPUs this unit would be measured on."""


class DiskFull(RuntimeError):
    """The model filesystem cannot hold the next download."""

# Host metadata. Keyed by the slug used in registry `runs[].host`.
# IMPORTANT: BOTH `name` (display) AND the slug key (used in URLs / filenames)
# are public. Do NOT use internal hostnames, datacenter/site identifiers,
# or runner labels (e.g. "spark1-shanghai", "halo2-shanghai"). Use neutral
# product-style identifiers — e.g. "dgx-spark-01", "strix-halo-01".
#
# `backends` maps backend slug -> default container image (resolved against
# INFER_REGISTRY). Per-run override: set `image: "<full-ref>"` on the run
# entry. Global override: pass `--image=<full-ref>`.
HOSTS = {
    "dgx-spark-01": {
        "name": "DGX Spark",
        "vendor": "NVIDIA",
        "chip": "GB10",
        "vram_gb": 128,
        "form": "apu_minipc",
        "models_root": "/opt/inferstation/models",
        "backends": {
            # Weekly mirror of upstream's CUDA 13 server image (dockerfiles/daily.sh, spark track).
            # Upstream's CUDA 12 image has no GB10 (sm_121) code and is much slower here.
            "cuda":   f"{GHCR_REGISTRY}/llama-cuda-spark:latest",
            "vulkan": f"{GHCR_REGISTRY}/llama-vulkan-spark:latest",
            "vllm":   f"{GHCR_REGISTRY}/vllm-cuda-spark:latest",
        },
    },
    "ryzen-ai-max-395-03": {
        "name": "Strix Halo",
        "vendor": "AMD",
        "chip": "Strix Halo / Radeon 8060S (gfx1151)",
        "vram_gb": 128,
        "form": "apu_minipc",
        "models_root": "/opt/inferstation/models",
        "backends": {
            "rocm":      f"{GHCR_REGISTRY}/llama-rocm-halo:latest",
            "vulkan":    f"{GHCR_REGISTRY}/llama-vulkan-halo:latest",
            "vllm-rocm": f"{GHCR_REGISTRY}/vllm-rocm-halo:latest",
            "radiance":  f"{GHCR_REGISTRY}/radiance-rocm:latest",
            "strata":    f"{GHCR_REGISTRY}/strata-rocm-halo:latest",
        },
    },
    "rtx-4090-sh": {
        "name": "RTX 4090",
        "vendor": "NVIDIA",
        "chip": "AD102 (sm_89) x2",
        "vram_gb": 96,
        "form": "workstation",
        "models_root": "/dc/inferstation-models",
        "backends": {
            # Weekly mirror of upstream's CUDA 12 server image, which has sm_89 code. The CUDA 13
            # image declares driver requirements that this host's 590.48 driver does not meet.
            "cuda": f"{GHCR_REGISTRY}/llama-cuda-4090:latest",
            "vulkan": f"{GHCR_REGISTRY}/llama-vulkan-4090:latest",
            "vllm": f"{GHCR_REGISTRY}/vllm-cuda-4090:latest",
        },
    },
    "radeon-r9700-sh": {
        "name": "Radeon AI PRO R9700",
        "vendor": "AMD",
        "chip": "RDNA4 gfx1200 x2",
        "vram_gb": 64,
        "form": "workstation",
        "models_root": "/opt/inferstation/models",
        "backends": {
            "rocm": f"{GHCR_REGISTRY}/llama-rocm-r9700:latest",
            "vulkan": f"{GHCR_REGISTRY}/llama-vulkan-r9700:latest",
            "vllm-rocm": f"{GHCR_REGISTRY}/vllm-rocm-r9700-main:latest",
            "radiance": f"{GHCR_REGISTRY}/radiance-rocm:latest",
            "strata": f"{GHCR_REGISTRY}/strata-rocm-r9700:latest",
        },
    },
    "radeon-w7900d": {
        "name": "Radeon PRO W7900 Dual",
        "vendor": "AMD",
        "chip": "RDNA3 gfx1100 x2",
        "vram_gb": 96,
        "form": "workstation",
        "models_root": os.environ.get("INFERSTATION_W7900_MODELS_ROOT", os.path.expanduser("~/inferstation/models")),
        "backends": {
            "vllm-rocm": f"{GHCR_REGISTRY}/vllm-rocm-w7900-main:latest",
        },
    },
}

WEEKLY_TEMPLATE_HOST = "dgx-spark-01"
WEEKLY_BACKEND_MAP = {
    "ryzen-ai-max-395-03": {
        "cuda": "rocm",
        "vulkan": "vulkan",
        "vllm": "vllm-rocm",
    },
    "rtx-4090-sh": {
        "cuda": "cuda",
        "vulkan": "vulkan",
        "vllm": "vllm",
    },
    "radeon-r9700-sh": {
        "cuda": "rocm",
        "vulkan": "vulkan",
        "vllm": "vllm-rocm",
    },
}
WEEKLY_DOCKER_EXTRA = {
    ("ryzen-ai-max-395-03", "vulkan"): (
        "--device=/dev/dri --group-add video --security-opt seccomp=unconfined "
        "-e VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.json"
    ),
    ("radeon-r9700-sh", "vulkan"): (
        "--device=/dev/dri --group-add video --security-opt seccomp=unconfined "
        "-e VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.json"
    ),
    ("rtx-4090-sh", "vulkan"): (
        "--device nvidia.com/gpu=all "
        "-e VK_DRIVER_FILES=/etc/vulkan/icd.d/nvidia_icd.json"
    ),
    # Upstream vllm-openai images declare NVIDIA_REQUIRE_CUDA=cuda>=13.2; the 4090
    # driver (590.48, CUDA 13.1) runs their cu130 torch fine, so skip the label check.
    ("rtx-4090-sh", "vllm"): "--gpus all --shm-size 16g --ipc=host -e NVIDIA_DISABLE_REQUIRE=1",
}
REPRESENTATIVE_MODELS = {
    "minicpm5-2.6b",
    "qwen3.6-35b-a3b",
    "gemma-4-26b-a4b-it",
}
REPRESENTATIVE_GGUF_QUANTS = {"Q8_0", "UD-Q4_K_M"}
REPRESENTATIVE_VLLM_QUANTS = {"BF16"}


def run_key(entry: dict) -> tuple:
    if "npls" in entry:
        npl_key = tuple(int(x) for x in entry["npls"])
    else:
        npl_key = (int(entry.get("npl", 1)),)
    return (
        entry["host"],
        entry["model"],
        entry["quant"],
        entry.get("backend", "cuda"),
        npl_key,
    )


def expand_weekly_runs(runs: list[dict]) -> list[dict]:
    """Expand the canonical Spark recipe to the other weekly host classes.

    `bench/registry.yaml` keeps Spark as the full recipe template. Weekly jobs
    filter by public host slug, so synthesize equivalent host-specific entries
    for Halo, 4090, and R9700 while preserving explicit entries in the registry.
    """
    expanded = [{k: v for k, v in r.items() if k != "weekly_hosts"} for r in runs]
    seen = {run_key(r) for r in expanded}
    templates = [r for r in runs if r.get("host") == WEEKLY_TEMPLATE_HOST]
    for host, backend_map in WEEKLY_BACKEND_MAP.items():
        for template in templates:
            # `weekly_hosts` limits a template to the hosts whose memory holds it
            # (big MoE models only fit the 128 GB unified-memory boxes).
            allowed = template.get("weekly_hosts")
            if allowed is not None and host not in allowed:
                continue
            src_backend = template.get("backend", "cuda")
            dst_backend = backend_map.get(src_backend)
            if not dst_backend:
                continue
            entry = dict(template)
            entry.pop("weekly_hosts", None)
            entry["host"] = host
            entry["backend"] = dst_backend
            entry.pop("image", None)
            entry.pop("docker_extra", None)
            docker_extra = WEEKLY_DOCKER_EXTRA.get((host, dst_backend))
            if docker_extra:
                entry["docker_extra"] = docker_extra
            overrides = entry.pop("weekly_overrides", {}) or {}
            entry.update(overrides.get(host, {}) or {})
            key = run_key(entry)
            if key in seen:
                continue
            seen.add(key)
            expanded.append(entry)
    return expanded


def representative_runs(runs: list[dict]) -> list[dict]:
    out = []
    for entry in runs:
        model = entry["model"]
        quant = entry["quant"]
        backend = entry.get("backend", "cuda")
        npl = int(entry.get("npl", 1))
        if model not in REPRESENTATIVE_MODELS:
            continue
        if entry["host"] == "rtx-4090-sh" and backend == "vulkan" and npl > 4:
            continue
        if backend in {"vllm", "vllm-rocm"}:
            if quant in REPRESENTATIVE_VLLM_QUANTS:
                out.append(entry)
            continue
        if quant in REPRESENTATIVE_GGUF_QUANTS:
            out.append(entry)
    return out


def host_slugs() -> set[str]:
    return set(HOSTS)


def scope_base_runs(expanded_runs: list[dict], scope: str, flt: str) -> list[dict]:
    """Choose the source run list before applying filters.

    Scheduled matrix jobs pass a host slug as --filter. That should still mean
    "representative weekly set for this host", not "full sweep for this host".
    Manual model/quant/backend filters intentionally use the full expanded set.
    """
    if scope != "representative":
        return expanded_runs
    keys = {k.strip() for k in flt.split(",") if k.strip()}
    if not keys or keys <= host_slugs():
        return representative_runs(expanded_runs)
    return expanded_runs


def sh(
    cmd: str,
    *,
    capture: bool = False,
    check: bool = True,
    display_cmd: str | None = None,
) -> str:
    print(f"$ {display_cmd or cmd}", flush=True)
    if capture:
        out = subprocess.run(cmd, shell=True, check=check, text=True, capture_output=True)
        return out.stdout
    subprocess.run(cmd, shell=True, check=check)
    return ""


def retry_command(
    cmd: str,
    *,
    attempts: int,
    label: str,
    capture: bool = False,
    display_cmd: str | None = None,
    sleeper=time.sleep,
) -> str:
    """Run an infrastructure command with bounded exponential backoff."""
    for attempt in range(1, attempts + 1):
        try:
            return sh(cmd, capture=capture, display_cmd=display_cmd)
        except subprocess.CalledProcessError:
            if attempt >= attempts:
                raise
            delay = min(RETRY_DELAY_SECONDS * (2 ** (attempt - 1)), 60)
            print(
                f"[retry] {label} failed attempt {attempt}/{attempts}; "
                f"retrying in {delay}s",
                file=sys.stderr,
                flush=True,
            )
            sleeper(delay)
    raise AssertionError("retry loop exhausted")


def host_test(path: str) -> bool:
    """Test for file existence on the host (not in the runner container)."""
    rc = subprocess.run(
        f"{DOCKER} run --rm -v /:/hostfs:ro alpine:3 test -f /hostfs{shlex.quote(path)}",
        shell=True,
    ).returncode
    return rc == 0


def host_dir_test(path: str) -> bool:
    """Test for directory existence on the host (not in the runner container)."""
    rc = subprocess.run(
        f"{DOCKER} run --rm -v /:/hostfs:ro alpine:3 test -d /hostfs{shlex.quote(path)}",
        shell=True,
    ).returncode
    return rc == 0


def host_readlink(path: str) -> str:
    out = sh(
        f"{DOCKER} run --rm -v /:/hostfs:ro alpine:3 readlink -f /hostfs{shlex.quote(path)}",
        capture=True,
    ).strip()
    return out.removeprefix("/hostfs")


SPLIT_GGUF_RE = re.compile(r"^(?P<stem>.*)-00001-of-(?P<total>\d{5})\.gguf$")


def gguf_parts(filename: str) -> list[str]:
    """All files of a GGUF: the name itself, or every part of a split GGUF."""
    m = SPLIT_GGUF_RE.match(filename)
    if not m:
        return [filename]
    total = int(m.group("total"))
    return [f"{m.group('stem')}-{i:05d}-of-{total:05d}.gguf" for i in range(1, total + 1)]


def host_model_size(path: str) -> int:
    """Bytes of a model file, summing every part of a split GGUF."""
    directory, name = os.path.split(path)
    return sum(host_file_size(f"{directory}/{part}") for part in gguf_parts(name))


def host_file_size(path: str) -> int:
    out = sh(
        f"{DOCKER} run --rm -v /:/hostfs:ro alpine:3 stat -L -c %s /hostfs{shlex.quote(path)}",
        capture=True,
    ).strip()
    return int(out)


def host_any_exists(paths: list[str]) -> bool:
    """Whether any of the paths (file or directory) exists on the host."""
    targets = " ".join(shlex.quote(f"/hostfs{path}") for path in paths)
    script = f'for p in {targets}; do [ -e "$p" ] && exit 0; done; exit 1'
    rc = subprocess.run(
        f"{DOCKER} run --rm -v /:/hostfs:ro alpine:3 sh -c {shlex.quote(script)}",
        shell=True,
    ).returncode
    return rc == 0


def host_free_gib(path: str) -> float | None:
    """Free space on the host filesystem holding `path` (or its nearest existing parent); None if unknown."""
    script = (
        f"p={shlex.quote(f'/hostfs{path}')}; "
        'while [ ! -e "$p" ]; do p=$(dirname "$p"); done; df -Pk "$p" | tail -n 1'
    )
    try:
        out = sh(
            f"{DOCKER} run --rm -v /:/hostfs:ro alpine:3 sh -c {shlex.quote(script)}",
            capture=True,
        )
        return int(out.split()[3]) / 2**20
    except (subprocess.CalledProcessError, IndexError, ValueError, AttributeError):
        return None


def require_free_disk(path: str, need_gib: float, what: str) -> None:
    """Fail before a download that the filesystem cannot hold.

    A download that fills the disk does not just fail its own unit: it leaves a
    partial file behind and takes the runner (and everyone else on the host) down.
    """
    free = host_free_gib(path)
    if free is not None and free < need_gib:
        raise DiskFull(f"not enough disk for {what}: need about {need_gib:.0f} GiB, have {free:.0f} GiB")


def resolve_image(entry: dict, host_cfg: dict, backend: str, override: str | None) -> str:
    """Pick the container image for one run.

    Precedence (highest first):
      1. CLI/env --image override
      2. Per-run `image:` field in registry.yaml
      3. Host's `backends[<backend>]` default (private InferStation registry)
    """
    if override:
        return override
    if entry.get("image"):
        return str(entry["image"])
    host_backends = host_cfg.get("backends") or {}
    if backend not in host_backends:
        raise SystemExit(
            f"host {entry['host']!r} has no default image for backend {backend!r}; "
            f"set runs[].image or extend HOSTS[host].backends."
        )
    return host_backends[backend]


# Workstations with several GPUs: every unit gets exactly `tp` GPUs.
# Value = usable weight budget per GPU in GiB (R9700 28GB/卡 rule, 48GB cards keep 4GiB headroom).
MULTI_GPU_HOSTS = {"rtx-4090-sh": 44, "radeon-r9700-sh": 28, "radeon-w7900d": 44}
# Default GPUs (amd-smi / nvidia-smi index) per shared host; BENCH_GPU_DEVICE overrides.
# R9700：amd-smi 2、1 即总线 43、23（ROCm 1、3）。12-26 前是 3、2；3 号的显存被别的常驻服务占着，周测等不到它。
GPU_POOLS = {"radeon-r9700-sh": "2,1"}
# The R9700 host has eight NUMA nodes and kernel.numa_balancing=1: the kernel moves the server's memory between
# the nodes, and the amdgpu compute driver stops the process's GPU queues for every move. That took more than half
# of the throughput in some runs with 16 or 32 concurrent requests, at random, also with nobody else on the host.
# The kernel leaves memory with an explicit policy alone, so bind the server to all nodes; pages still go to the
# nearest node first, as by default. 238 is set_mempolicy on x86-64, 2 is MPOL_BIND. perl is part of every Ubuntu
# image, numactl is not. Docker's default seccomp profile blocks the call; the unit then fails instead of being
# measured the old way.
NUMA_BIND_ALL = {("radeon-r9700-sh", "rocm")}
NUMA_BIND_ALL_EXEC = (
    """perl -e '$m = pack("Q", ~0); syscall(238, 2, $m, 65) == 0 or die "set_mempolicy: $!\\n"; """
    """exec @ARGV or die "exec: $!\\n"' """
)
_RENDER_NODES: list[str] | None = None


def host_render_nodes() -> list[str]:
    """AMD render nodes ordered by PCI address, which is the amd-smi index order."""
    global _RENDER_NODES
    if _RENDER_NODES is None:
        out = sh(f"{DOCKER} run --rm -v /dev/dri:/d:ro alpine:3 ls -l /d/by-path", capture=True)
        pairs = re.findall(r"pci-(\S+)-render -> \.\./(renderD\d+)", out)
        if not pairs:
            raise RuntimeError("no /dev/dri/by-path render nodes found")
        _RENDER_NODES = [f"/dev/dri/{node}" for _, node in sorted(pairs)]
    return _RENDER_NODES


def min_tp_fit(host: str, model_bytes: int) -> int:
    """Fewest GPUs (1, 2, 4, 8) whose weight budget holds the model."""
    budget = MULTI_GPU_HOSTS.get(host)
    if budget is None:
        return 1
    for tp in (1, 2, 4, 8):
        if model_bytes <= tp * budget * 2**30:
            return tp
    raise ValueError(f"{model_bytes / 2**30:.1f} GiB does not fit {host}")


def select_gpu_devices(host: str, tp: int) -> list[str] | None:
    """Return the GPU ids a unit may see, or None to leave visibility alone."""
    if tp < 1:
        raise ValueError(f"invalid tp: {tp}")
    gpu_devices = os.environ.get("BENCH_GPU_DEVICE", "").strip() or GPU_POOLS.get(host, "")
    if not gpu_devices:
        if host not in MULTI_GPU_HOSTS:
            return None
        return [str(i) for i in range(tp)]
    if not re.fullmatch(r"\d+(,\d+)*", gpu_devices):
        raise ValueError(f"invalid BENCH_GPU_DEVICE: {gpu_devices!r}")
    device_ids = [str(int(value)) for value in gpu_devices.split(",")]
    if len(device_ids) != len(set(device_ids)):
        raise ValueError(f"duplicate BENCH_GPU_DEVICE: {gpu_devices!r}")
    if len(device_ids) < tp:
        raise ValueError(f"GPU list {gpu_devices!r} (BENCH_GPU_DEVICE or GPU_POOLS) has fewer than tp={tp} GPUs")
    return device_ids[:tp]


def numeric_groups(docker_extra: str) -> str:
    """Replace `--group-add NAME` with the host's group number.

    Docker looks a name up in the image's /etc/group. The Radiance image has no such file, so
    `--group-add video` fails there ("Unable to find group video"); a number needs no lookup.
    A name the host does not know is left for Docker to report.
    """
    def number(match: re.Match) -> str:
        try:
            return f"--group-add {grp.getgrnam(match.group(1)).gr_gid}"
        except KeyError:
            return match.group(0)

    return re.sub(r"--group-add ([A-Za-z_][\w-]*)", number, docker_extra)


def apply_gpu_device(docker_extra: str, host: str = "", tp: int = 1) -> str:
    """Restrict a Docker launch to the GPUs chosen by select_gpu_devices."""
    device_ids = select_gpu_devices(host, tp)
    if device_ids is None:
        return docker_extra
    gpu_devices = ",".join(device_ids)
    if "--gpus all" in docker_extra:
        return docker_extra.replace("--gpus all", f"--gpus '\"device={gpu_devices}\"'", 1)
    if "--device nvidia.com/gpu=all" in docker_extra:
        devices = " ".join(
            f"--device nvidia.com/gpu={device_id}" for device_id in device_ids
        )
        return docker_extra.replace("--device nvidia.com/gpu=all", devices, 1)
    dri = re.compile(r"--device=/dev/dri(?=\s|$)")
    if dri.search(docker_extra):
        # Pass only the chosen render nodes; HIP/ROCr/Vulkan indices disagree on shared hosts.
        nodes = host_render_nodes()
        if max(int(i) for i in device_ids) >= len(nodes):
            raise ValueError(f"GPU ids {gpu_devices} exceed {len(nodes)} render nodes")
        devices = " ".join(f"--device={nodes[int(i)]}" for i in device_ids)
        return dri.sub(devices, docker_extra, count=1)
    raise ValueError("GPU pinning requires NVIDIA, ROCm or Vulkan Docker args")


def amd_gpu_memory_mib() -> list[int]:
    """MiB in use (VRAM + GTT) on every amdgpu card, ordered by PCI address, which is the amd-smi index order."""
    cards: dict[str, int] = {}
    for dev in Path("/sys/class/drm").glob("card[0-9]*/device"):
        try:
            used = int((dev / "mem_info_vram_used").read_text()) + int((dev / "mem_info_gtt_used").read_text())
        except (OSError, ValueError):
            continue  # connector entries and non-amdgpu cards
        cards[os.path.basename(os.path.realpath(dev))] = used // 2**20
    return [used for _, used in sorted(cards.items())]


def gpu_memory_in_use(host: str, tp: int) -> list[tuple[str, int]]:
    """(GPU index, MiB in use) for the GPUs a unit would run on; empty when it cannot be read.

    Only AMD hosts are covered: their idle baseline is known (well under 1 GiB
    per card). The NVIDIA hosts are not checked until theirs has been looked at.
    """
    if HOSTS.get(host, {}).get("vendor") != "AMD":
        return []
    used = amd_gpu_memory_mib()
    device_ids = select_gpu_devices(host, tp)
    if device_ids is None:
        device_ids = [str(i) for i in range(len(used))]
    if not used or max((int(i) for i in device_ids), default=0) >= len(used):
        return []
    return [(i, used[int(i)]) for i in device_ids]


# Seconds this batch may still spend waiting for busy GPUs, shared by all units.
_GPU_WAIT_LEFT_S = GPU_IDLE_WAIT_S


def require_idle_gpus(host: str, tp: int, *, sleeper=time.sleep) -> None:
    """Refuse to measure on GPUs that another process is using.

    Shared hosts hand the same cards to several users. A unit started on a card
    that is busy either fails to load or, worse, completes and records a number
    several times too low that looks like any other result. Wait for the cards
    within a per-batch budget; once it is spent, fail units straight away.
    """
    global _GPU_WAIT_LEFT_S
    if GPU_IDLE_MAX_MIB <= 0:
        return
    waited = 0
    while True:
        busy = [(gpu, mib) for gpu, mib in gpu_memory_in_use(host, tp) if mib > GPU_IDLE_MAX_MIB]
        if not busy:
            if waited:
                print(f"[gpu-busy] GPUs free after {waited}s", flush=True)
            return
        detail = ", ".join(f"GPU {gpu}: {mib} MiB" for gpu, mib in busy)
        if _GPU_WAIT_LEFT_S <= 0:
            break
        if not waited:
            print(f"[gpu-busy] {detail}; waiting up to {_GPU_WAIT_LEFT_S}s", flush=True)
            annotate("warning", "bench waiting for GPU", f"{host}: {detail} in use by another process")
        step = min(15, _GPU_WAIT_LEFT_S)
        sleeper(step)
        _GPU_WAIT_LEFT_S -= step
        waited += step
    raise GpuBusy(
        f"GPU in use by another process ({detail}; idle limit {GPU_IDLE_MAX_MIB} MiB); "
        "refusing to measure on a shared GPU"
    )


def resolve_gpu_memory_utilization(entry: dict) -> float:
    override = os.environ.get("BENCH_GPU_MEMORY_UTILIZATION", "").strip()
    raw_value = override or entry.get("gpu_memory_utilization", 0.85)
    try:
        value = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid GPU memory utilization: {raw_value!r}") from exc
    if not 0 < value <= 1:
        raise ValueError(f"GPU memory utilization must be in (0, 1], got {value}")
    return value


def ensure_image(image_ref: str, *, backend: str) -> str:
    """Make sure `image_ref` is present locally; return engine version/commit.

    Always pulls if missing (no fallback to local build). Mutable `latest` tags
    are refreshed even when cached. Engine version is extracted with a backend-specific probe:
      - llama.cpp: `cat /opt/llama.cpp/commit.txt` if present, else
        `llama-cli --version` last word.
      - vllm:     `python3 -c 'import vllm; print(vllm.__version__)'`
    """
    have = sh(f"{DOCKER} images -q {image_ref}", capture=True).strip()
    image_tag = image_ref.rsplit(":", 1)[-1] if ":" in image_ref.rsplit("/", 1)[-1] else "latest"
    if not have or image_tag == "latest":
        retry_command(
            f"{DOCKER} pull {shlex.quote(image_ref)}",
            attempts=PULL_ATTEMPTS,
            label=f"docker pull {image_ref}",
        )

    if backend in RELEASE_BACKENDS:
        # Upstream release images carry their version as an OCI label.
        label = sh(
            f"{DOCKER} image inspect --format "
            f"'{{{{index .Config.Labels \"org.opencontainers.image.version\"}}}}' {shlex.quote(image_ref)}",
            capture=True,
        ).strip()
        return label if label and label != "<no value>" else "unknown"

    if backend in ("vllm", "vllm-rocm"):
        ver = sh(
            f"{DOCKER} run --rm --entrypoint python3 {image_ref} "
            f"-c 'import vllm; print(vllm.__version__)'",
            capture=True,
        ).strip().splitlines()[-1]
        return ver.split("+", 1)[-1] if "+" in ver else ver

    cmd = (
        "for f in /opt/llama.cpp/commit.txt /usr/local/share/llama.cpp/commit.txt; do "
        "[ -s \"$f\" ] && { cat \"$f\"; exit 0; }; done; "
        "for p in /app/llama-server /usr/local/bin/llama-server /usr/bin/llama-server "
        "/opt/llama.cpp/llama-server; do "
        "[ -x \"$p\" ] && { \"$p\" --version 2>&1 | head -n 1; exit 0; }; done; "
        "command -v llama-cli >/dev/null && llama-cli --version 2>&1 | head -n 1"
    )
    out = sh(
        f"{DOCKER} run --rm --entrypoint sh {image_ref} -c {shlex.quote(cmd)}",
        capture=True,
    ).strip()
    version_commit = re.search(r"\(([0-9a-f]{7,40})\)", out)
    if version_commit:
        return version_commit.group(1)
    return out or "unknown"


def image_digest(image_ref: str) -> str:
    """Return the pulled manifest digest for an image, or an empty string."""
    if "@sha256:" in image_ref:
        return image_ref.rsplit("@", 1)[-1]
    out = sh(
        f"{DOCKER} image inspect --format '{{{{json .RepoDigests}}}}' {shlex.quote(image_ref)}",
        capture=True,
    ).strip()
    repo_digests = (json.loads(out) if out else []) or []
    repository = image_ref.rsplit(":", 1)[0] if ":" in image_ref.rsplit("/", 1)[-1] else image_ref
    matching = [item for item in repo_digests if item.partition("@")[0] == repository]
    selected = matching[0] if matching else (repo_digests[0] if repo_digests else "")
    return selected.partition("@")[2]


def ensure_model(host_cfg: dict, model_slug: str, model_def: dict, quant: str) -> str:
    """Make sure the model files for (model, quant) are on the host.

    Returns:
      - For GGUF quants: absolute path to the .gguf file.
      - For hf-snapshot quants: absolute path to the snapshot directory.
    """
    qdef = model_def["quants"][quant]
    fmt = qdef.get("format", "gguf")
    host_dir = model_def.get("host_dir", model_slug)

    if fmt == "hf-snapshot":
        # vLLM-style: materialize a full snapshot at the host-specific target.
        local_path = (qdef.get("local_paths") or {}).get(host_cfg.get("slug", "")) or qdef.get("local_path")
        snap_dir = local_path.rstrip("/") if local_path else f"{host_cfg['models_root']}/{host_dir}-{quant}"
        if host_test(f"{snap_dir}/config.json"):
            print(f"[ok] {snap_dir} already present")
            return snap_dir

        archive_url = qdef.get("archive_url") or model_def.get("archive_url")
        archive_url = os.path.expandvars(archive_url) if archive_url else archive_url
        if archive_url and "$" in archive_url:
            raise RuntimeError(f"unset variable in archive_url {archive_url!r}; set INFERSTATION_MODEL_MIRROR")
        archive_sha256 = qdef.get("archive_sha256") or model_def.get("archive_sha256")
        # Size is not known before the download: about 2 GiB per billion parameters at 16 bit, less when quantized.
        gib_per_b = 2.0 if "16" in quant else 1.1 if "8" in quant else 0.7 if "4" in quant else 2.0
        weights_gib = float(model_def.get("params_b") or 0) * gib_per_b
        if archive_url:
            if not archive_sha256:
                raise RuntimeError(f"missing archive_sha256 for {model_slug}:{quant}")
            # The archive and its extracted copy are on disk at the same time.
            require_free_disk(snap_dir, weights_gib * 2 + MIN_FREE_DISK_GIB, f"{model_slug}:{quant}")
            archive_path = f"{snap_dir}.download.tar"
            partial_dir = f"{snap_dir}.partial"
            parent_dir = os.path.dirname(snap_dir)
            script = (
                "set -eu; "
                f"rm -rf {shlex.quote(partial_dir)}; "
                f"mkdir -p {shlex.quote(parent_dir)} {shlex.quote(partial_dir)}; "
                f"trap 'rm -rf {shlex.quote(partial_dir)}' EXIT; "
                f"attempt=1; until curl -fL --retry 2 --retry-all-errors --retry-delay 5 "
                f"--connect-timeout 30 --continue-at - -o {shlex.quote(archive_path)} "
                f"{shlex.quote(archive_url)}; do "
                f"if [ \"$attempt\" -ge {DOWNLOAD_ATTEMPTS} ]; then exit 1; fi; "
                "delay=$((attempt * 10)); echo \"download retry $attempt "
                f"/{DOWNLOAD_ATTEMPTS} in ${{delay}}s\" >&2; sleep \"$delay\"; "
                "attempt=$((attempt + 1)); done; "
                f"if ! printf '%s  %s\n' {shlex.quote(archive_sha256)} "
                f"{shlex.quote(archive_path)} | sha256sum -c -; then "
                f"rm -f {shlex.quote(archive_path)}; exit 1; fi; "
                f"tar -xf {shlex.quote(archive_path)} -C {shlex.quote(partial_dir)}; "
                f"test -f {shlex.quote(f'{partial_dir}/config.json')}; "
                f"rm -rf {shlex.quote(snap_dir)}; "
                f"mv {shlex.quote(partial_dir)} {shlex.quote(snap_dir)}; "
                f"rm -f {shlex.quote(archive_path)}"
            )
            print(f"[dl] {archive_url} -> {snap_dir}")
            sh(script)
            return snap_dir

        repo = qdef.get("hf_repo") or model_def.get("hf_repo")
        if not repo:
            raise RuntimeError(f"no snapshot source configured for {model_slug}:{quant}")
        require_free_disk(snap_dir, weights_gib + MIN_FREE_DISK_GIB, f"{model_slug}:{quant}")
        partial_dir = f"{snap_dir}.partial"
        parent_dir = os.path.dirname(snap_dir)
        sh(
            f"{DOCKER} run --rm -v /:/hostfs alpine:3 "
            f"sh -c {shlex.quote(f'rm -rf /hostfs{partial_dir} && mkdir -p /hostfs{parent_dir} /hostfs{partial_dir}')}"
        )
        # Use `hf download` from an arm64-friendly python image.
        # Defaults to https://huggingface.co (hf-mirror.com breaks newer
        # huggingface_hub HEAD validation). HF_TOKEN raises the rate limit
        # and unlocks faster CDN endpoints; hf_transfer further parallelizes
        # multi-GB downloads.
        pip_pkgs = "huggingface_hub hf_transfer"
        inner = (
            f"pip install --quiet --no-cache-dir {pip_pkgs} && "
            f"hf download {shlex.quote(repo)} --local-dir /dst "
            "--exclude '.hf/*'"
        )
        # Let Docker copy HF_TOKEN from this process. Never put the secret in
        # argv: CalledProcessError includes argv and is printed in job summaries.
        token_run_env = "-e HF_TOKEN " if HF_TOKEN else ""
        token_display_env = "-e HF_TOKEN=<redacted> " if HF_TOKEN else ""
        snapshot_cmd = (
            f"{DOCKER} run --rm --network host --user 0:0 "
            f"-v {shlex.quote(partial_dir)}:/dst "
            f"-e HF_HOME=/dst/.hf "
            f"-e HF_ENDPOINT={shlex.quote(HF_ENDPOINT)} "
            f"-e HF_HUB_ENABLE_HF_TRANSFER=1 "
            f"-e HF_HUB_ETAG_TIMEOUT=60 "
            f"{token_run_env}"
            f"python:3.11-slim "
            f"sh -c {shlex.quote(inner)}"
        )
        display_snapshot_cmd = snapshot_cmd.replace(token_run_env, token_display_env)
        try:
            retry_command(
                snapshot_cmd,
                attempts=DOWNLOAD_ATTEMPTS,
                label=f"hf download {repo}",
                display_cmd=display_snapshot_cmd,
            )
            if not host_test(f"{partial_dir}/config.json"):
                raise RuntimeError(f"downloaded snapshot has no config.json: {repo}")
            sh(
                f"{DOCKER} run --rm -v /:/hostfs alpine:3 "
                f"sh -c {shlex.quote(f'rm -rf /hostfs{snap_dir} && mv /hostfs{partial_dir} /hostfs{snap_dir}')}"
            )
        except Exception:
            sh(
                f"{DOCKER} run --rm -v /:/hostfs alpine:3 "
                f"sh -c {shlex.quote(f'rm -rf /hostfs{partial_dir}')}"
            )
            raise
        return snap_dir

    # Default: single-file GGUF.
    # Split GGUFs ("<name>-00001-of-0000N.gguf") download every part; llama.cpp
    # loads the first part and finds the rest next to it.
    first_fn = qdef["filename"]
    model_dir = f"{host_cfg['models_root']}/{host_dir}"
    path = f"{model_dir}/{first_fn}"
    parts = gguf_parts(first_fn)
    if all(host_test(f"{model_dir}/{part}") for part in parts):
        print(f"[ok] {path} already present")
        return path
    repo = qdef.get("hf_repo") or model_def.get("hf_repo")
    download_url = qdef.get("download_url")
    download_url = os.path.expandvars(download_url) if download_url else download_url
    if download_url and len(parts) > 1:
        raise RuntimeError(f"download_url is single-file only; split GGUF {model_slug}:{quant} needs hf_repo")
    if download_url and "$" in download_url:
        if not repo:
            raise RuntimeError(f"unset variable in download_url {download_url!r}; set INFERSTATION_MODEL_MIRROR")
        print(f"[warn] unset variable in {download_url!r}; falling back to {HF_ENDPOINT}")
        download_url = None
    if not download_url and not repo:
        raise RuntimeError(f"missing {path} and no hf_repo configured for {model_slug}:{quant}")
    for fn in parts:
        if host_test(f"{model_dir}/{fn}"):
            continue
        url = download_url or f"{HF_ENDPOINT}/{repo}/resolve/main/{fn}"
        print(f"[dl] {url} -> {model_dir}/{fn}")
        part_dir = os.path.dirname(f"{model_dir}/{fn}")
        sh(
            f"{DOCKER} run --rm -v /:/hostfs alpine:3 "
            f"sh -c {shlex.quote(f'mkdir -p /hostfs{part_dir}')}"
        )
        # curlimages/curl runs as uid 100; the model dir was created by alpine
        # (root) so we need --user 0:0 to be able to write into it.
        dst = f"/dst/{fn}"
        partial = f"{dst}.partial"
        curl_cmd = (
            "set -eu; "
            "if [ -n \"${HF_TOKEN:-}\" ]; then "
            "set -- -H \"Authorization: Bearer ${HF_TOKEN}\"; else set --; fi; "
            f"expected=$(curl -fsSIL --retry 8 --retry-all-errors --retry-delay 5 "
            f"--connect-timeout 30 \"$@\" {shlex.quote(url)} | "
            "awk 'tolower($1) == \"content-length:\" { gsub(\"\\r\", \"\", $2); n=$2 } END { print n }'); "
            "if [ -z \"$expected\" ] || [ \"$expected\" -le 0 ]; then "
            "echo \"missing content length\" >&2; exit 1; fi; "
            f"current=$([ -f {shlex.quote(partial)} ] && wc -c < {shlex.quote(partial)} || echo 0); "
            f"if [ \"$current\" -gt \"$expected\" ]; then rm -f {shlex.quote(partial)}; current=0; fi; "
            # Do not start a download the filesystem cannot hold: filling the disk takes the host down.
            "avail=$(df -Pk /dst | awk 'NR == 2 { print $4 }'); "
            f"need=$(( (expected - current) / 1024 + {MIN_FREE_DISK_GIB} * 1048576 )); "
            "if [ -n \"$avail\" ] && [ \"$avail\" -lt \"$need\" ]; then "
            "echo \"not enough disk: need ${need} KiB, have ${avail} KiB\" >&2; "
            f"exit {DISK_FULL_EXIT}; fi; "
            "attempt=1; while :; do "
            f"curl -fL --retry 2 --retry-all-errors --retry-delay 5 --connect-timeout 30 "
            f"--continue-at - \"$@\" -o {shlex.quote(partial)} {shlex.quote(url)} || true; "
            f"current=$([ -f {shlex.quote(partial)} ] && wc -c < {shlex.quote(partial)} || echo 0); "
            "if [ \"$current\" -eq \"$expected\" ]; then break; fi; "
            f"if [ \"$attempt\" -ge {DOWNLOAD_ATTEMPTS} ]; then exit 1; fi; "
            "delay=$((attempt * 10)); echo \"download retry $attempt "
            f"/{DOWNLOAD_ATTEMPTS} in ${{delay}}s\" >&2; sleep \"$delay\"; "
            "attempt=$((attempt + 1)); done; "
            f"actual=$(wc -c < {shlex.quote(partial)}); "
            "if [ -z \"$expected\" ] || [ \"$expected\" -le 0 ] || [ \"$actual\" -ne \"$expected\" ]; then "
            "echo \"download size mismatch: expected=$expected actual=$actual\" >&2; exit 1; fi; "
            f"mv -f {shlex.quote(partial)} {shlex.quote(dst)}"
        )
        use_hf_auth = bool(HF_TOKEN and not download_url)
        token_env = "-e HF_TOKEN=<redacted> " if use_hf_auth else ""
        # `docker run -e NAME` inherits NAME without embedding its value in argv.
        token_run_env = "-e HF_TOKEN " if use_hf_auth else ""
        cmd = (
            f"{DOCKER} run --rm --network host --user 0:0 "
            f"-v {shlex.quote(model_dir)}:/dst "
            f"{token_run_env}"
            f"curlimages/curl:8.10.1 "
            f"sh -c {shlex.quote(curl_cmd)}"
        )
        display_cmd = cmd.replace(token_run_env, token_env) if token_run_env else cmd
        print(f"$ {display_cmd}", flush=True)
        subprocess.run(cmd, shell=True, check=True)
    return path



def cleanup_model(host_cfg: dict, model_slug: str, model_def: dict, quant: str) -> None:
    """Remove the (model, quant) artifact from the host to free disk.

    Safe to call after the last benchmark referencing this quant has completed.
    Handles both GGUF single-file quants and hf-snapshot directories. The
    parent model dir is also removed once it becomes empty.
    """
    qdef = model_def["quants"][quant]
    fmt = qdef.get("format", "gguf")
    host_dir = model_def.get("host_dir", model_slug)
    if fmt == "hf-snapshot":
        local_path = (qdef.get("local_paths") or {}).get(host_cfg.get("slug", "")) or qdef.get("local_path")
        snap_dir = local_path.rstrip("/") if local_path else f"{host_cfg['models_root']}/{host_dir}-{quant}"
        # An interrupted download leaves only the staging copies; they are as large as the model.
        leftovers = [snap_dir, f"{snap_dir}.partial", f"{snap_dir}.download.tar"]
        if not host_any_exists(leftovers):
            return
        print(f"[cleanup] rm -rf {' '.join(leftovers)}")
        targets = " ".join(f"/hostfs{path}" for path in leftovers)
        sh(
            f"{DOCKER} run --rm -v /:/hostfs alpine:3 "
            f"sh -c {shlex.quote(f'rm -rf {targets}')}"
        )
        return
    model_dir = f"{host_cfg['models_root']}/{host_dir}"
    paths = [f"{model_dir}/{fn}" for fn in gguf_parts(qdef["filename"])]
    if not host_any_exists(paths + [f"{path}.partial" for path in paths]):
        return
    print(f"[cleanup] rm {' '.join(paths)}")
    targets = " ".join(f"/hostfs{path} /hostfs{path}.partial" for path in paths)
    dirs = sorted({os.path.dirname(path) for path in paths} | {model_dir}, key=len, reverse=True)
    rmdirs = " ".join(f"/hostfs{d}" for d in dirs)
    sh(
        f"{DOCKER} run --rm -v /:/hostfs alpine:3 "
        f"sh -c {shlex.quote(f'rm -f {targets} && (rmdir {rmdirs} 2>/dev/null || true)')}"
    )


def cleanup_weekly_models(host_cfg: dict, models: dict) -> None:
    """Remove all weekly benchmark model artifacts for this host.

    This is intentionally host-local and registry-driven: it only removes the
    directories/files that bench/registry.yaml can create under models_root.
    """
    seen: set[tuple[str, str]] = set()
    for model_slug, model_def in models.items():
        for quant in (model_def.get("quants") or {}):
            key = (model_slug, quant)
            if key in seen:
                continue
            seen.add(key)
            cleanup_model(host_cfg, model_slug, model_def, quant)


def sanitize_container_part(value: str) -> str:
    out = "".join(c.lower() if c.isalnum() else "-" for c in value)
    return "-".join(part for part in out.split("-") if part)[:48] or "bench"


def container_exists(name: str) -> bool:
    out = subprocess.run(
        f"{DOCKER} ps -a -q --filter {shlex.quote(f'name=^/{name}$')}",
        shell=True,
        text=True,
        capture_output=True,
    )
    return bool((out.stdout or "").strip())


def remove_container(name: str, *, attempts: int = 3, sleeper=time.sleep) -> None:
    """Remove a bench container and make sure it is really gone.

    A server stuck inside the GPU driver ignores SIGKILL: `docker rm -f` fails,
    the container keeps its GPU memory, and every later unit on the host fails
    or is measured on a degraded machine. Ignoring that error let a shard run
    on for hours after the host had stopped being usable.
    """
    cmd = f"{DOCKER} rm -f {shlex.quote(name)}"
    print(f"$ {cmd}", flush=True)
    for attempt in range(1, attempts + 1):
        try:
            subprocess.run(cmd, shell=True, text=True, capture_output=True, timeout=CONTAINER_REMOVE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            pass
        if not container_exists(name):
            return
        if attempt < attempts:
            sleeper(RETRY_DELAY_SECONDS)
    raise HostUnusable(
        f"container {name} cannot be removed (its process is probably stuck in the GPU driver) "
        "and still holds GPU memory; the host needs manual cleanup or a reboot"
    )


def bench_driver_alive(pid: int) -> bool:
    """Whether `pid` is a bench-batch process on this host (container names end in <driver pid>-<port>)."""
    try:
        return b"bench-batch" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def stale_bench_containers() -> list[str]:
    """Bench containers left behind by an earlier run whose driver process is gone."""
    out = subprocess.run(
        f"{DOCKER} ps -a --filter name={BENCH_CONTAINER_PREFIX} --format '{{{{.Names}}}}'",
        shell=True,
        text=True,
        capture_output=True,
    )
    stale = []
    for name in (out.stdout or "").split():
        owner = re.search(r"-(\d+)-\d+$", name)
        if not name.startswith(BENCH_CONTAINER_PREFIX):
            continue
        if owner and int(owner.group(1)) != os.getpid() and bench_driver_alive(int(owner.group(1))):
            continue  # another batch on this host is using it
        stale.append(name)
    return stale


def preflight_host(host_cfg: dict) -> None:
    """Stop before the first unit when the host cannot give valid numbers."""
    for name in stale_bench_containers():
        print(f"[preflight] removing leftover container {name}", flush=True)
        remove_container(name)
    free = host_free_gib(host_cfg["models_root"])
    if free is not None and free < MIN_FREE_DISK_GIB:
        raise HostUnusable(
            f"only {free:.0f} GiB free for models; at least {MIN_FREE_DISK_GIB} GiB is needed before any download"
        )
    print(f"[preflight] {host_cfg.get('slug', '')}: free disk {'unknown' if free is None else f'{free:.0f} GiB'}", flush=True)


def get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def image_tag(image_ref: str) -> str:
    last = image_ref.rsplit("/", 1)[-1]
    if ":" in last:
        return last.rsplit(":", 1)[-1]
    if "@" in last:
        return last.split("@", 1)[-1]
    return "latest"


def quant_scheme(quant: str) -> str | None:
    if quant == "BF16":
        return "W16A16"
    if quant == "Q8_0":
        return "W8A8"
    if "Q4" in quant or "IQ4" in quant or "MXFP4" in quant:
        return "W4A16"
    return None


def accelerator_suffix(host_cfg: dict) -> str:
    chip = host_cfg.get("chip", "")
    for marker in ("gfx1151", "gfx1200", "gfx1201", "gfx1100", "sm_89", "sm_121"):
        if marker in chip:
            return f" ({marker})"
    if "GB10" in chip:
        return " (sm_121)"
    if "AD102" in chip:
        return " (sm_89)"
    return ""


def public_engine(backend: str, bcfg: dict, host_cfg: dict) -> dict:
    accel = accelerator_suffix(host_cfg)
    host_slug = host_cfg.get("slug", "")
    if backend in RELEASE_BACKENDS:
        return {
            "slug": bcfg["engine_slug"],
            "name": RELEASE_ENGINE_NAMES[backend],
            "backend": bcfg["engine_backend"],
            "build_flags": f"upstream release image{accel}",
            "file_suffix": bcfg["file_suffix"],
        }
    if backend == "rocm":
        return {
            "slug": "llamacpp-hip",
            "name": "llama.cpp",
            "backend": "ROCm/HIP",
            "build_flags": f"-DGGML_HIP=ON{accel}",
            "file_suffix": "llamacpp-hip",
        }
    if backend == "vllm-rocm":
        return {
            "slug": "vllm",
            "name": "vLLM",
            "backend": "ROCm/HIP · TRITON_ATTN",
            "build_flags": f"VLLM_TARGET_DEVICE=rocm{accel}",
            "file_suffix": "vllm",
        }
    if backend == "vllm":
        backend_name = "CUDA · TRITON_ATTN" if host_slug == "dgx-spark-01" else "CUDA"
        return {
            "slug": "vllm",
            "name": "vLLM",
            "backend": backend_name,
            "build_flags": f"VLLM_TARGET_DEVICE=cuda{accel}",
            "file_suffix": "vllm",
        }
    return {
        "slug": bcfg["engine_slug"],
        "name": "llama.cpp",
        "backend": bcfg["engine_backend"],
        "build_flags": f"{bcfg['build_flags']}{accel}" if bcfg.get("build_flags") else "",
        "file_suffix": bcfg["file_suffix"],
    }


def serve_stream_scenario_suffix(entry: dict) -> tuple[str, str]:
    backend = entry.get("backend", "cuda")
    host_slug = entry.get("host", "")
    if backend in {"vllm", "vllm-rocm"} and host_slug in {"dgx-spark-01", "ryzen-ai-max-395-03"}:
        return "serve-stream-in512-out128-c1x4x16x32-attn-triton", "o128-triton-serve"
    return "serve-stream-in512-out128-c1x4x16x32", "o128-serve"


def current_run_date() -> str:
    return os.environ.get("BENCH_RUN_DATE") or datetime.datetime.utcnow().strftime("%Y-%m-%d")


def expected_serve_record_paths(entry: dict, host_cfg: dict, bcfg: dict, *, run_date: str | None = None) -> list[Path]:
    backend = entry.get("backend", "cuda")
    public = public_engine(backend, bcfg, host_cfg)
    result_host = entry.get("result_host") or entry["host"]
    if "npls" in entry:
        npls = [int(x) for x in entry["npls"]]
    else:
        npls = [int(entry.get("npl", 1))]
    scenario, serve_suffix = serve_stream_scenario_suffix(entry)
    del scenario
    date = run_date or current_run_date()
    out = []
    for npl in npls:
        b_slug = "" if npl == 1 else f"-bs{npl}"
        out.append(REPO / f"data/runs/{date}/{result_host}-{entry['model']}-{entry['quant']}{b_slug}-{public['file_suffix']}-{serve_suffix}.json")
    return out


def successful_serve_record(path: Path) -> bool:
    try:
        record = json.loads(path.read_text())
    except Exception:
        return False
    if record.get("usability_tag") not in (None, "ok"):
        return False
    if not (record.get("decode_toks_per_s") or record.get("tg_toks_per_s")):
        return False
    raw = record.get("raw_llamabench") or []
    return all(int(r.get("failed") or 0) == 0 and int(r.get("completed") or 0) > 0 for r in raw)


def has_successful_record_any_date(expected_path: Path) -> bool:
    return any(successful_serve_record(path) for path in REPO.glob(f"data/runs/*/{expected_path.name}"))


def has_successful_record(expected_path: Path, mode: str) -> bool:
    if mode == "none":
        return False
    if mode == "date":
        return successful_serve_record(expected_path)
    if mode == "any":
        return has_successful_record_any_date(expected_path)
    raise SystemExit(f"invalid resume mode: {mode}")


def auth_headers(api_key: str = "") -> dict:
    headers = {"User-Agent": "inferstation-bench/1"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def json_request(url: str, *, timeout: float = 30.0, api_key: str = "") -> tuple[int, str]:
    req = urllib.request.Request(url, headers=auth_headers(api_key))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return int(e.code), e.read().decode("utf-8", "replace")
    except (OSError, http.client.HTTPException) as e:
        # URLError, plus resets/short reads while the server is still coming up.
        return 0, str(e)


def wait_health(
    base_url: str,
    container_name: str,
    *,
    timeout_s: int = 1800,
    path: str = "/health",
    api_key: str = "",
) -> None:
    deadline = time.monotonic() + timeout_s
    last = ""
    while time.monotonic() < deadline:
        status, body = json_request(f"{base_url}{path}", timeout=5, api_key=api_key)
        if 200 <= status < 300:
            return
        last = f"HTTP {status}: {body[:200]}"
        rc = subprocess.run(
            f"{DOCKER} inspect -f '{{{{.State.Running}}}}' {shlex.quote(container_name)}",
            shell=True,
            text=True,
            capture_output=True,
        )
        if rc.returncode == 0 and rc.stdout.strip() == "false":
            logs = subprocess.run(
                f"{DOCKER} logs --tail 200 {shlex.quote(container_name)}",
                shell=True,
                text=True,
                capture_output=True,
            )
            raise RuntimeError(f"server container exited before health check passed\n{logs.stdout}\n{logs.stderr}")
        time.sleep(2)
    logs = subprocess.run(
        f"{DOCKER} logs --tail 200 {shlex.quote(container_name)}",
        shell=True,
        text=True,
        capture_output=True,
    )
    raise RuntimeError(f"server health timeout after {timeout_s}s; last={last}\n{logs.stdout}\n{logs.stderr}")


CPU_FALLBACK_MARKERS = ("no usable GPU found", "compiled without support for GPU offload")


def assert_llama_on_gpu(container_name: str) -> None:
    """Fail the unit when llama-server silently fell back to CPU."""
    logs = subprocess.run(
        f"{DOCKER} logs {shlex.quote(container_name)}",
        shell=True,
        text=True,
        capture_output=True,
    )
    text = logs.stdout + logs.stderr
    for marker in CPU_FALLBACK_MARKERS:
        if marker in text:
            raise RuntimeError(f"llama-server has no GPU ({marker!r}); refusing CPU result")


def make_prompt(seq: int, approx_tokens: int) -> str:
    sentence = f"InferStation request {seq}: the quick brown fox jumps over the lazy dog. "
    reps = max(1, approx_tokens // 9 + 1)
    return (sentence * reps).strip()


def stream_completion(
    base_url: str,
    model: str,
    prompt: str,
    output_len: int,
    *,
    timeout_s: int,
    api: str = "completions",
    api_key: str = "",
) -> dict:
    """One streamed request. `api="chat"` is for servers without /v1/completions (Strata)."""
    chat = api == "chat"
    payload = {
        "model": model,
        **({"messages": [{"role": "user", "content": prompt}]} if chat else {"prompt": prompt}),
        "max_tokens": output_len,
        "temperature": 0,
        "stream": True,
        "ignore_eos": True,
        "stream_options": {"include_usage": True},
    }

    def run_once(body: dict) -> dict:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/v1/chat/completions" if chat else f"{base_url}/v1/completions",
            data=data,
            headers={"Content-Type": "application/json", **auth_headers(api_key)},
            method="POST",
        )
        submit_t = time.perf_counter()
        first_t: float | None = None
        chunk_times: list[float] = []
        usage: dict = {}
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            for raw in resp:
                now = time.perf_counter()
                line = raw.decode("utf-8", "replace").strip()
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                text = line[5:].strip()
                if text == "[DONE]":
                    break
                try:
                    event = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if event.get("usage"):
                    usage = event["usage"] or usage
                for choice in event.get("choices", []) or []:
                    delta = choice.get("text")
                    if delta is None:
                        message = choice.get("delta") or {}
                        # Thinking models stream reasoning first; it is output too.
                        delta = message.get("content") or message.get("reasoning_content") or message.get("reasoning")
                    if delta:
                        if first_t is None:
                            first_t = now
                        chunk_times.append(now)
        end_t = time.perf_counter()
        if chat and not usage.get("completion_tokens"):
            # A chat server may stop early; without usage, claiming output_len would inflate the rate.
            raise RuntimeError("chat stream returned no usage.completion_tokens")
        completion_tokens = int(usage.get("completion_tokens") or output_len)
        prompt_tokens = int(usage.get("prompt_tokens") or 0) or None
        ttft_s = (first_t or end_t) - submit_t
        latency_s = end_t - submit_t
        tpot_s = (latency_s - ttft_s) / max(completion_tokens - 1, 1)
        itl_ms = [
            (chunk_times[i] - chunk_times[i - 1]) * 1000.0
            for i in range(1, len(chunk_times))
        ]
        return {
            "latency_s": latency_s,
            "ttft_s": ttft_s,
            "tpot_s": tpot_s,
            "itl_ms": itl_ms,
            "completion_tokens": completion_tokens,
            "prompt_tokens": prompt_tokens,
        }

    try:
        return run_once(payload)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        if e.code in (400, 422) and "stream_options" in body:
            payload.pop("stream_options", None)
            return run_once(payload)
        raise RuntimeError(f"completion HTTP {e.code}: {body[:500]}") from e


def pct(values: list[float], percentile: int) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[percentile - 1]


def mean(values: list[float]) -> float | None:
    return statistics.fmean(values) if values else None


def stddev(values: list[float]) -> float | None:
    return statistics.stdev(values) if len(values) > 1 else (0.0 if values else None)


def run_serve_client(
    base_url: str,
    model_name: str,
    *,
    concurrency: int,
    input_len: int,
    output_len: int,
    api: str = "completions",
    api_key: str = "",
) -> dict:
    # Historical serve-stream runs used 8 prompts for c1/c4, 16 for c16, 32 for c32.
    num_prompts = max(8, concurrency)
    # Slow Halo C32 Vulkan cases have measured p99 TTFT near 2,900 seconds.
    # Keep one request timeout above that legitimate envelope; whole units still
    # have a bounded retry and the Actions job has its own outer timeout.
    timeout_s = int(os.environ.get("BENCH_REQUEST_TIMEOUT", "3600"))

    for warmup_id in range(2):
        stream_completion(
            base_url,
            model_name,
            make_prompt(100000 + warmup_id, 32),
            8,
            timeout_s=min(timeout_s, 300),
            api=api,
            api_key=api_key,
        )

    results: list[dict] = []
    errors: list[str] = []
    lock = threading.Lock()

    def worker(seq: int) -> None:
        try:
            result = stream_completion(
                base_url,
                model_name,
                make_prompt(seq, input_len),
                output_len,
                timeout_s=timeout_s,
                api=api,
                api_key=api_key,
            )
            with lock:
                results.append(result)
        except Exception as e:  # noqa: BLE001
            with lock:
                errors.append(str(e))

    start_t = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(worker, i) for i in range(num_prompts)]
        concurrent.futures.wait(futures)
    duration_s = time.perf_counter() - start_t

    completed = len(results)
    failed = len(errors)
    if failed or completed != num_prompts:
        raise RuntimeError(f"serve-stream failed: completed={completed}/{num_prompts}, errors={errors[:3]}")

    ttft_ms = [r["ttft_s"] * 1000.0 for r in results]
    tpot_ms = [r["tpot_s"] * 1000.0 for r in results]
    e2e_ms = [r["latency_s"] * 1000.0 for r in results]
    itl_ms = [x for r in results for x in r["itl_ms"]]
    prefill_tps = [
        input_len / max(r["ttft_s"] - r["tpot_s"], 1e-9)
        for r in results
    ]
    total_output_tokens = sum(int(r["completion_tokens"]) for r in results)
    total_input_tokens = completed * input_len
    output_throughput = total_output_tokens / duration_s if duration_s > 0 else None
    total_throughput = (total_input_tokens + total_output_tokens) / duration_s if duration_s > 0 else None

    return {
        "completed": completed,
        "failed": failed,
        "num_prompts": num_prompts,
        "max_concurrency": concurrency,
        "input_len": input_len,
        "output_len": output_len,
        "duration_s": duration_s,
        "request_throughput": completed / duration_s if duration_s > 0 else None,
        "output_throughput": output_throughput,
        "total_output_tokens": total_output_tokens,
        "total_input_tokens": total_input_tokens,
        "total_throughput": total_throughput,
        "decode_throughput": output_throughput,
        "prefill_throughput": mean(prefill_tps),
        "median_prefill_throughput": statistics.median(prefill_tps) if prefill_tps else None,
        "mean_ttft_ms": mean(ttft_ms),
        "median_ttft_ms": statistics.median(ttft_ms) if ttft_ms else None,
        "std_ttft_ms": stddev(ttft_ms),
        "p99_ttft_ms": pct(ttft_ms, 99),
        "mean_tpot_ms": mean(tpot_ms),
        "median_tpot_ms": statistics.median(tpot_ms) if tpot_ms else None,
        "std_tpot_ms": stddev(tpot_ms),
        "p99_tpot_ms": pct(tpot_ms, 99),
        "mean_itl_ms": mean(itl_ms),
        "median_itl_ms": statistics.median(itl_ms) if itl_ms else None,
        "std_itl_ms": stddev(itl_ms),
        "p99_itl_ms": pct(itl_ms, 99),
        "mean_e2el_ms": mean(e2e_ms),
        "median_e2el_ms": statistics.median(e2e_ms) if e2e_ms else None,
    }


def write_serve_record(
    entry: dict,
    host_cfg: dict,
    model_def: dict,
    bcfg: dict,
    image_ref: str,
    image_manifest_digest: str,
    engine_commit: str,
    server_cmd: str,
    bench: dict,
) -> Path:
    host_slug = entry["host"]
    result_host_slug = entry.get("result_host") or host_slug
    model_slug = entry["model"]
    quant = entry["quant"]
    backend = entry.get("backend", "cuda")
    public = public_engine(backend, bcfg, host_cfg)
    npl = int(bench["max_concurrency"])
    b_slug = "" if npl == 1 else f"-bs{npl}"
    run_date = current_run_date()
    scenario, serve_suffix = serve_stream_scenario_suffix(entry)
    out_rel = f"data/runs/{run_date}/{result_host_slug}-{model_slug}-{quant}{b_slug}-{public['file_suffix']}-{serve_suffix}.json"
    out_abs = REPO / out_rel
    out_abs.parent.mkdir(parents=True, exist_ok=True)

    run_id = os.environ.get("GITHUB_RUN_ID", "manual")
    repo_slug = os.environ.get("GITHUB_REPOSITORY", "InferStation/InferStation")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    log_url = f"{server}/{repo_slug}/actions/runs/{run_id}" if run_id != "manual" else ""
    scheme = quant_scheme(quant)
    model_record = {
        "slug": model_slug,
        "name": model_def["name"],
        "params_b": model_def["params_b"],
        "quantization": quant,
        "source_url": model_def.get("source_url", ""),
    }
    if scheme:
        model_record["scheme"] = scheme

    notes = (
        f"serve stream: completed={bench['completed']}/{bench['num_prompts']}, "
        f"ttft={bench['mean_ttft_ms']:.0f}ms tpot={bench['mean_tpot_ms']:.1f}ms; "
        f"prefill={bench['prefill_throughput']:.3g} decode={bench['decode_throughput']:.4g} "
        f"total={bench['total_throughput']:.4g} tok/s; "
        f"req_tput={bench['request_throughput']:.3f}/s"
    )
    record = {
        "schema_version": 0,
        "run_date": run_date,
        "host": {
            "slug": result_host_slug,
            "name": host_cfg["name"],
            "vendor": host_cfg["vendor"],
            "chip": host_cfg["chip"],
            "vram_gb": host_cfg["vram_gb"],
            "deployment_form": host_cfg["form"],
        },
        "model": model_record,
        "engine": {
            "slug": public["slug"],
            "name": public["name"],
            "version": engine_commit,
            "commit": engine_commit if public["name"] == "llama.cpp" else "",
            "backend": public["backend"],
            "build_flags": public["build_flags"],
        },
        "command": server_cmd,
        "pp_test": f"in{bench['input_len']}",
        "pp_toks_per_s": bench["prefill_throughput"],
        "tg_test": f"out{bench['output_len']}",
        "tg_toks_per_s": bench["decode_throughput"],
        "combined_toks_per_s": bench["total_throughput"],
        "ttft_ms": bench["mean_ttft_ms"],
        "tpot_ms": bench["mean_tpot_ms"],
        "prefill_toks_per_s": bench["prefill_throughput"],
        "decode_toks_per_s": bench["decode_throughput"],
        "total_toks_per_s": bench["total_throughput"],
        "ctx": None,
        "batch": npl,
        "concurrency": npl,
        "n_gpu_layers": None,
        "vram_used_gb": None,
        "gpu_count": int(entry.get("tp", 1)),
        "scenario": scenario,
        "image": image_ref,
        "image_tag": image_tag(image_ref),
        "image_digest": image_manifest_digest,
        "usability_tag": "ok",
        "log_url": log_url,
        "source_url": log_url,
        "notes": notes,
        "raw_llamabench": [bench],
    }
    out_abs.write_text(json.dumps(record, indent=2) + "\n")
    print(f"wrote {out_abs}")
    print(f"[result] bs={npl} image={image_ref} {notes}", flush=True)
    return out_abs


def run_one_vllm(entry: dict, models: dict, image_override: str | None) -> Path:
    """Run the historical online serve-stream benchmark through vLLM."""
    host_slug = entry["host"]
    host_cfg = HOSTS[host_slug]
    host_cfg = dict(host_cfg)
    host_cfg["slug"] = host_slug
    model_slug = entry["model"]
    quant = entry["quant"]
    backend = entry.get("backend", "vllm")
    bcfg = BACKENDS[backend]
    tp = int(entry.get("tp", 1))
    docker_extra = apply_gpu_device(
        entry.get("docker_extra") or bcfg["docker_extra"], host_slug, tp
    )
    model_def = models[model_slug]
    require_idle_gpus(host_slug, tp)  # before the download: no point fetching weights for a busy GPU
    snap_dir = ensure_model(host_cfg, model_slug, model_def, quant)
    real_dir = host_readlink(snap_dir) or snap_dir
    image_ref = resolve_image(entry, host_cfg, backend, image_override)
    engine_commit = ensure_image(image_ref, backend=backend)
    image_manifest_digest = image_digest(image_ref)
    pp = int(entry.get("pp", 512))
    tg = int(entry.get("tg", 128))
    npl = int(entry.get("npl", 1))
    server_max_seqs = int(entry.get("server_max_seqs", SERVE_MAX_CONCURRENCY))

    port = get_free_port()
    container_name = (
        f"inferstation-bench-{sanitize_container_part(host_slug)}-"
        f"{sanitize_container_part(model_slug)}-{sanitize_container_part(quant)}-"
        f"{os.getpid()}-{port}"
    )
    model_name = "inferstation-bench"
    max_model_len = int(entry.get("max_model_len", max(2048, (pp + tg) * 2 + 1024)))
    gpu_mem_util = resolve_gpu_memory_utilization(entry)
    vllm_args = shlex.join(shlex.split(str(entry.get("vllm_args", ""))))
    inner_cmd = (
        f"exec vllm serve /model "
        f"--served-model-name {shlex.quote(model_name)} "
        f"--host 0.0.0.0 --port {port} "
        f"--dtype bfloat16 "
        f"--max-model-len {max_model_len} "
        f"--max-num-seqs {server_max_seqs} "
        f"--tensor-parallel-size {tp} "
        f"--gpu-memory-utilization {gpu_mem_util} "
        f"--trust-remote-code"
        f"{f' {vllm_args}' if vllm_args else ''}"
    )
    base_url = f"http://127.0.0.1:{port}"
    require_idle_gpus(host_slug, tp)
    sh(f"{DOCKER} rm -f {shlex.quote(container_name)} >/dev/null 2>&1 || true", check=False)
    try:
        sh(
            f"{DOCKER} run -d --name {shlex.quote(container_name)} {docker_extra} --network host "
            f"--entrypoint bash "
            f"-v {shlex.quote(real_dir)}:/model:ro "
            f"{image_ref} "
            f"-lc {shlex.quote(inner_cmd)}"
        )
        wait_health(base_url, container_name)
        bench = run_serve_client(base_url, model_name, concurrency=npl, input_len=pp, output_len=tg)
        return write_serve_record(
            entry,
            host_cfg,
            model_def,
            bcfg,
            image_ref,
            image_manifest_digest,
            engine_commit,
            inner_cmd,
            bench,
        )
    except Exception:
        logs = subprocess.run(
            f"{DOCKER} logs --tail 200 {shlex.quote(container_name)}",
            shell=True,
            text=True,
            capture_output=True,
        )
        if logs.stdout or logs.stderr:
            print(logs.stdout, file=sys.stderr)
            print(logs.stderr, file=sys.stderr)
        raise
    finally:
        remove_container(container_name)


def served_model_id(base_url: str, api_key: str = "") -> str:
    status, body = json_request(f"{base_url}/v1/models", timeout=10, api_key=api_key)
    if not 200 <= status < 300:
        raise RuntimeError(f"/v1/models HTTP {status}: {body[:200]}")
    data = (json.loads(body).get("data") or [])
    if not data or not data[0].get("id"):
        raise RuntimeError(f"/v1/models lists no model: {body[:200]}")
    return str(data[0]["id"])


def wait_generation(base_url: str, container_name: str, *, api: str, api_key: str, timeout_s: int) -> str:
    """Wait until the server really generates; return the served model id.

    Strata answers /v1/models while its engine is still loading, so readiness
    is one short successful request, not a status endpoint.
    """
    deadline = time.monotonic() + timeout_s
    last = ""
    while time.monotonic() < deadline:
        wait_health(
            base_url, container_name, path="/v1/models", api_key=api_key,
            timeout_s=max(1, int(deadline - time.monotonic())),
        )
        try:
            model_name = served_model_id(base_url, api_key)
            stream_completion(base_url, model_name, "Hello", 4, timeout_s=300, api=api, api_key=api_key)
            return model_name
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
            time.sleep(10)
    raise RuntimeError(f"server health timeout after {timeout_s}s; no generation; last={last}")


def release_server_command(entry: dict, qdef: dict, backend: str, *, port: int, model_fn: str, tp: int) -> tuple[str, str]:
    """Return (docker env/entrypoint args, public command text) for a release-image server."""
    ctx = int(entry.get("ctx", 32768))
    extra_env = {str(k): str(v) for k, v in (entry.get("env") or {}).items()}
    if backend == "radiance":
        # Same serve settings as the model card: int8 KV cache, n-gram table read from disk,
        # speculative decoding off so the number is comparable with the other engines.
        config = (
            f'{{server: {{host: "0.0.0.0", port: {port}}}, models: {{inferstation-bench: {{'
            f"model: /models/{model_fn}, tp: {tp}, max-num-seqs: {SERVE_MAX_CONCURRENCY}, "
            f"max-model-len: {ctx}, kv-cache-dtype: i8, ngram-placement: disk, "
            f"num-speculative-tokens: 0}}}}}}"
        )
        inner = f"echo {shlex.quote(config)} > /tmp/radiance.yaml && exec radiance --config /tmp/radiance.yaml"
        env_args = "".join(f"-e {shlex.quote(f'{k}={v}')} " for k, v in extra_env.items())
        return f"{env_args}--entrypoint sh", f"sh -c {shlex.quote(inner)}"
    strata = qdef.get("strata") or {}
    if not strata.get("family") or not strata.get("model"):
        raise RuntimeError("strata runs need quants.<quant>.strata.{family,model} in registry.yaml")
    env = {
        "MODEL_PATH": "/models",
        "FAMILY": str(strata["family"]),
        "MODEL": str(strata["model"]),
        "PORT": str(port),
        "CONTEXT": str(ctx),
        "API_KEY": STRATA_API_KEY,
        "VISION": "off",
        "DRAFTING": "off",
        "TUNE": "quick",
        "STRATA_ENGINE_READY_S": "3600",
        **extra_env,
    }
    env_text = " ".join(f"{k}={v}" for k, v in env.items())
    env_args = " ".join(f"-e {shlex.quote(f'{k}={v}')}" for k, v in env.items())
    return env_args, f"env {env_text} /opt/strata/entrypoint.sh run"


def run_one_release(entry: dict, models: dict, image_override: str | None) -> list[Path]:
    """Serve-stream benchmark through an upstream release image (Radiance, Strata)."""
    host_slug = entry["host"]
    host_cfg = dict(HOSTS[host_slug])
    host_cfg["slug"] = host_slug
    model_slug = entry["model"]
    quant = entry["quant"]
    backend = entry["backend"]
    bcfg = BACKENDS[backend]
    model_def = models[model_slug]
    qdef = model_def["quants"][quant]
    tp = int(entry.get("tp", 1))
    require_idle_gpus(host_slug, tp)  # before the download: no point fetching weights for a busy GPU
    model_path = ensure_model(host_cfg, model_slug, model_def, quant)
    real_path = host_readlink(model_path)
    real_dir = os.path.dirname(real_path)
    real_fn = os.path.basename(real_path)
    entry = dict(entry, tp=tp)
    image_ref = resolve_image(entry, host_cfg, backend, image_override)
    engine_version = ensure_image(image_ref, backend=backend)
    image_manifest_digest = image_digest(image_ref)
    npls = [int(x) for x in entry["npls"]] if "npls" in entry else [int(entry.get("npl", 1))]
    pp = int(entry.get("pp", 512))
    tg = int(entry.get("tg", 128))
    api = "chat" if backend == "strata" else "completions"
    api_key = STRATA_API_KEY if backend == "strata" else ""

    port = get_free_port()
    container_name = (
        f"inferstation-bench-{sanitize_container_part(host_slug)}-"
        f"{sanitize_container_part(model_slug)}-{sanitize_container_part(quant)}-"
        f"{os.getpid()}-{port}"
    )
    run_args, cmd_text = release_server_command(entry, qdef, backend, port=port, model_fn=real_fn, tp=tp)
    docker_extra = numeric_groups(
        apply_gpu_device(entry.get("docker_extra") or bcfg["docker_extra"], host_slug, tp)
    )
    # Radiance takes its command after the image; Strata runs its own entrypoint from env.
    tail = f" -c {shlex.quote(shlex.split(cmd_text)[2])}" if backend == "radiance" else ""
    base_url = f"http://127.0.0.1:{port}"
    require_idle_gpus(host_slug, tp)
    sh(f"{DOCKER} rm -f {shlex.quote(container_name)} >/dev/null 2>&1 || true", check=False)
    try:
        sh(
            f"{DOCKER} run -d --name {shlex.quote(container_name)} {docker_extra} --network host "
            f"{run_args} -v {shlex.quote(real_dir)}:/models:ro {image_ref}{tail}"
        )
        model_name = wait_generation(
            base_url, container_name, api=api, api_key=api_key, timeout_s=RELEASE_READY_TIMEOUT_S
        )
        out_paths: list[Path] = []
        for npl in npls:
            bench = run_serve_client(
                base_url, model_name, concurrency=npl, input_len=pp, output_len=tg, api=api, api_key=api_key
            )
            out_paths.append(
                write_serve_record(
                    entry, host_cfg, model_def, bcfg, image_ref, image_manifest_digest, engine_version, cmd_text, bench
                )
            )
        return out_paths
    except Exception:
        logs = subprocess.run(
            f"{DOCKER} logs --tail 200 {shlex.quote(container_name)}", shell=True, text=True, capture_output=True
        )
        if logs.stdout or logs.stderr:
            print(logs.stdout, file=sys.stderr)
            print(logs.stderr, file=sys.stderr)
        raise
    finally:
        remove_container(container_name)


def release_already_benchmarked(entry: dict, image_override: str | None) -> bool:
    """True when every record of this unit already exists for the current release image.

    Release backends follow upstream releases, not the calendar: the weekly image
    job leaves `:latest` untouched when there is no new release, so its digest is
    the same as in the records of the last run and the unit is skipped.
    """
    backend = entry.get("backend", "cuda")
    if backend not in RELEASE_BACKENDS or os.environ.get("BENCH_FORCE_RELEASE_RERUN") == "1":
        return False
    host_cfg = dict(HOSTS[entry["host"]])
    host_cfg["slug"] = entry["host"]
    image_ref = resolve_image(entry, host_cfg, backend, image_override)
    ensure_image(image_ref, backend=backend)  # refreshes :latest; a no-op when unchanged
    digest = image_digest(image_ref)
    if not digest:
        return False

    def done(expected: Path) -> bool:
        for path in REPO.glob(f"data/runs/*/{expected.name}"):
            if not successful_serve_record(path):
                continue
            try:
                if json.loads(path.read_text()).get("image_digest") == digest:
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    return all(done(path) for path in expected_serve_record_paths(entry, host_cfg, BACKENDS[backend]))


def run_one(entry: dict, models: dict, image_override: str | None) -> list[Path]:
    backend = entry.get("backend", "cuda")
    if backend in RELEASE_BACKENDS:
        return run_one_release(entry, models, image_override)
    if backend in ("vllm", "vllm-rocm"):
        # vllm runner takes a single npl per docker invocation; iterate the
        # npls list at this layer so registry stays uniform.
        if "npls" in entry:
            vllm_npls = [int(x) for x in entry["npls"]]
        else:
            vllm_npls = [int(entry.get("npl", 1))]
        out_paths: list[Path] = []
        for npl in vllm_npls:
            sub = dict(entry); sub.pop("npls", None); sub["npl"] = npl
            out_paths.append(run_one_vllm(sub, models, image_override))
        return out_paths
    host_slug = entry["host"]
    host_cfg = HOSTS[host_slug]
    host_cfg = dict(host_cfg)
    host_cfg["slug"] = host_slug
    model_slug = entry["model"]
    quant = entry["quant"]
    bcfg = BACKENDS[backend]
    model_def = models[model_slug]
    # Before the download: no point fetching weights for a busy GPU. The exact GPU set is checked again in serve().
    require_idle_gpus(host_slug, int(entry.get("tp", 1)))
    model_path = ensure_model(host_cfg, model_slug, model_def, quant)
    real_path = host_readlink(model_path)
    real_dir = os.path.dirname(real_path)
    real_fn = os.path.basename(real_path)
    if "tp" in entry:
        tp = int(entry["tp"])
    elif host_slug in MULTI_GPU_HOSTS:
        tp = min_tp_fit(host_slug, host_model_size(real_path))
    else:
        tp = 1
    can_grow = "tp" not in entry and host_slug in MULTI_GPU_HOSTS and tp == 1
    entry = dict(entry, tp=tp)
    image_ref = resolve_image(entry, host_cfg, backend, image_override)
    engine_commit = ensure_image(image_ref, backend=backend)
    image_manifest_digest = image_digest(image_ref)
    # Serve-stream runs one server per (model, quant, backend) entry and drives
    # the recipe-declared concurrency level through an OpenAI-compatible client.
    if "npls" in entry:
        npls = [int(x) for x in entry["npls"]]
    else:
        npls = [int(entry.get("npl", 1))]
    pp = int(entry.get("pp", 512))
    tg = int(entry.get("tg", 128))
    max_npl = max(npls)

    def serve(unit: dict) -> list[Path]:
        tp = int(unit["tp"])
        port = get_free_port()
        container_name = (
            f"inferstation-bench-{sanitize_container_part(host_slug)}-"
            f"{sanitize_container_part(model_slug)}-{sanitize_container_part(quant)}-"
            f"{os.getpid()}-{port}"
        )
        model_name = "inferstation-bench"
        ctx_size = int(unit.get("ctx", max(32768, max_npl * 2048)))
        cmd = (
            "server_bin=$(command -v llama-server || true); "
            "if [ -z \"$server_bin\" ]; then "
            "for p in /app/llama-server /usr/local/bin/llama-server /usr/bin/llama-server /opt/llama.cpp/llama-server; do "
            "[ -x \"$p\" ] && server_bin=\"$p\" && break; done; fi; "
            "[ -n \"$server_bin\" ] || { echo 'llama-server not found' >&2; exit 127; }; "
            f"exec {NUMA_BIND_ALL_EXEC if (host_slug, backend) in NUMA_BIND_ALL else ''}"
            f"\"$server_bin\" -m /models/{shlex.quote(real_fn)} -ngl 999 "
            f"--host 0.0.0.0 --port {port} --alias {shlex.quote(model_name)} "
            f"-c {ctx_size} -np {max_npl} -fa on -cb --no-webui"
            f"{' -sm none' if tp == 1 else ''}"
            # Per-run extra flags, e.g. `--load-mode none` for 100 GB-class MoE
            # models that do not fit through mmap on 128 GB unified memory.
            f"{(' ' + shlex.join(shlex.split(str(unit['llama_args'])))) if unit.get('llama_args') else ''}"
        )
        docker_extra = apply_gpu_device(
            unit.get("docker_extra") or bcfg["docker_extra"], host_slug, tp
        )
        base_url = f"http://127.0.0.1:{port}"
        require_idle_gpus(host_slug, tp)
        sh(f"{DOCKER} rm -f {shlex.quote(container_name)} >/dev/null 2>&1 || true", check=False)
        try:
            sh(
                f"{DOCKER} run -d --name {shlex.quote(container_name)} {docker_extra} --network host --entrypoint bash "
                f"-v {shlex.quote(real_dir)}:/models:ro {image_ref} "
                f"-lc {shlex.quote(cmd)}"
            )
            wait_health(base_url, container_name)
            assert_llama_on_gpu(container_name)
            out_paths: list[Path] = []
            for npl in npls:
                bench = run_serve_client(base_url, model_name, concurrency=npl, input_len=pp, output_len=tg)
                out_paths.append(
                    write_serve_record(
                        unit,
                        host_cfg,
                        model_def,
                        bcfg,
                        image_ref,
                        image_manifest_digest,
                        engine_commit,
                        cmd,
                        bench,
                    )
                )
            return out_paths
        except Exception:
            logs = subprocess.run(
                f"{DOCKER} logs --tail 200 {shlex.quote(container_name)}",
                shell=True,
                text=True,
                capture_output=True,
            )
            if logs.stdout or logs.stderr:
                print(logs.stdout, file=sys.stderr)
                print(logs.stderr, file=sys.stderr)
            raise
        finally:
            remove_container(container_name)

    try:
        return serve(entry)
    except RuntimeError as exc:
        # min_tp_fit counts weights only; the high-concurrency KV cache can still overflow one GPU.
        if not can_grow or not context_oom_failure(exc):
            raise
        try:
            select_gpu_devices(host_slug, 2)
        except ValueError:
            raise exc
        print(
            f"[tp-grow] {model_slug}:{quant}:{backend} context does not fit 1 GPU; retrying on 2",
            file=sys.stderr,
            flush=True,
        )
        return serve(dict(entry, tp=2))


GPU_OOM_MARKERS = ("out of memory", "failed to allocate", "erroroutofdevicememory")


def context_oom_failure(exc: Exception) -> bool:
    """Whether the weights loaded but the context (KV cache, compute buffers) did not fit in GPU memory."""
    # min_tp_fit sizes the weights to fit, so a failed weight load means another job holds the GPU.
    text = str(exc).lower()
    return "failed to initialize the context" in text and any(marker in text for marker in GPU_OOM_MARKERS)


def retryable_run_failure(exc: Exception) -> bool:
    """Whether rerunning a whole benchmark unit can recover this failure."""
    if isinstance(exc, (HostUnusable, GpuBusy, DiskFull)):
        return False
    if isinstance(exc, subprocess.CalledProcessError) and exc.returncode == DISK_FULL_EXIT:
        return False
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
        if "timed out" in str(reason).lower():
            return True
    text = str(exc).lower()
    command = str(exc.cmd).lower() if isinstance(exc, subprocess.CalledProcessError) else ""
    if any(marker in command for marker in ("docker pull", "curlimages/curl", "hf download")):
        return True
    transient_markers = (
        "could not resolve host",
        "temporary failure in name resolution",
        "connection reset",
        "connection timed out",
        "network is unreachable",
        "no route to host",
        "remote end closed connection",
        "unexpected eof",
        "broken pipe",
        "timed out",
        "server health timeout",
    )
    if any(marker in text for marker in transient_markers):
        return True
    return "serve-stream failed" in text and "timed out" in text


def run_one_with_retries(
    entry: dict,
    models: dict,
    image_override: str | None,
    *,
    runner=None,
    attempts: int | None = None,
    sleeper=time.sleep,
) -> list[Path]:
    """Retry a transiently failed unit from a fresh model server container."""
    operation = runner or run_one
    max_attempts = attempts if attempts is not None else UNIT_ATTEMPTS
    for attempt in range(1, max_attempts + 1):
        try:
            return operation(entry, models, image_override)
        except Exception as exc:
            if attempt >= max_attempts or not retryable_run_failure(exc):
                raise
            delay = min(RETRY_DELAY_SECONDS * attempt, 60)
            print(
                f"[retry-unit] transient failure attempt {attempt}/{max_attempts}: "
                f"{exc}; restarting in {delay}s",
                file=sys.stderr,
                flush=True,
            )
            sleeper(delay)
    raise AssertionError("unit retry loop exhausted")


def result_host_of(entry: dict) -> str:
    return entry.get("result_host") or entry["host"]


def unit_concurrency(entry: dict) -> list[int]:
    return [int(x) for x in entry["npls"]] if "npls" in entry else [int(entry.get("npl", 1))]


def failure_kind(exc: BaseException) -> str:
    """Coarse cause of a failed unit, for the failure report and the job summary."""
    if isinstance(exc, HostUnusable):
        return "host-unusable"
    if isinstance(exc, GpuBusy):
        return "gpu-busy"
    if isinstance(exc, DiskFull):
        return "disk"
    text = str(exc).lower()
    if isinstance(exc, subprocess.CalledProcessError):
        command = str(exc.cmd).lower()
        if exc.returncode == DISK_FULL_EXIT:
            return "disk"
        if "docker pull" in command or " pull " in command:
            return "image-pull"
        if any(marker in command for marker in ("curlimages/curl", "hf download", "curl -")):
            return "download"
        return "command"
    if "no space left" in text:
        return "disk"
    if "refusing cpu result" in text:
        return "cpu-fallback"
    if any(marker in text for marker in GPU_OOM_MARKERS):
        return "gpu-oom"
    if "server container exited" in text:
        return "server-exited"
    if "server health timeout" in text:
        return "server-timeout"
    if "serve-stream failed" in text:
        return "client"
    if "unset variable" in text or "no hf_repo configured" in text or "no snapshot source" in text:
        return "config"
    return "other"


PUBLIC_URL_HOSTS = ("huggingface.co", "hf-mirror.com", "ghcr.io", "github.com")


def public_reason(exc: BaseException) -> str:
    """One short line that is safe to commit to a public repository.

    Raw errors carry whole docker command lines and server logs, which hold
    internal mirror addresses, host paths and, potentially, credentials.
    """
    if isinstance(exc, subprocess.CalledProcessError):
        return f"command exited with status {exc.returncode}"
    lines = [re.sub(r"^\d+\.\d+\.\d+\.\d+\s+", "", line.strip()) for line in str(exc).splitlines()]
    lines = [line for line in lines if line]
    text = lines[0] if lines else type(exc).__name__
    hint = next(
        (line for line in reversed(lines[1:]) if re.search(r"error|fail|out of memory|unable|not found", line, re.I)),
        "",
    )
    if hint:
        text = f"{text} | {hint}"

    def url(match: re.Match) -> str:
        host = match.group(1).lower()
        return match.group(0) if host in PUBLIC_URL_HOSTS else "<url>"

    text = re.sub(r"https?://([^/\s'\"]+)[^\s'\"]*", url, text)
    text = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "<address>", text)
    text = re.sub(r"\b(?:hf|ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{8,}", "<redacted>", text)
    text = re.sub(r"(?i)\b(bearer|basic)\s+\S+", r"\1 <redacted>", text)
    text = re.sub(r"/(?:home|Users)/[^/\s]+", "/home/<user>", text)
    return text[:300]


def failure_key(item: dict) -> tuple:
    concurrency = item["concurrency"] if "concurrency" in item else unit_concurrency(item)
    return (item["model"], item["quant"], item.get("backend", "cuda"), tuple(int(x) for x in concurrency))


def write_failure_reports(
    attempted: list[dict],
    failed: list[tuple[dict, BaseException, str]],
    aborted: dict | None = None,
) -> list[Path]:
    """Keep data/failures/<run date>/<result host>.json in step with this batch.

    Failed units used to leave no trace outside the job log, so a missing
    result could not be told apart from a unit that was never planned. A unit
    tried again replaces its earlier entry (or drops it when it succeeded);
    entries for units this batch did not touch are kept.
    """
    run_date = current_run_date()
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    repo_slug = os.environ.get("GITHUB_REPOSITORY", "InferStation/InferStation")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    log_url = f"{server}/{repo_slug}/actions/runs/{run_id}" if run_id else ""
    hosts = {result_host_of(r) for r in attempted}
    if aborted:
        hosts.add(aborted["host"])
    written = []
    for host in sorted(hosts):
        path = FAILURES_DIR / run_date / f"{host}.json"
        try:
            previous = json.loads(path.read_text()).get("failures") or []
        except (OSError, ValueError, AttributeError):
            previous = []
        tried = {failure_key(r) for r in attempted if result_host_of(r) == host}
        failures = [item for item in previous if failure_key(item) not in tried]
        for run, exc, at in failed:
            if result_host_of(run) != host:
                continue
            failures.append({
                "model": run["model"],
                "quant": run["quant"],
                "backend": run.get("backend", "cuda"),
                "concurrency": unit_concurrency(run),
                "kind": failure_kind(exc),
                "reason": public_reason(exc),
                "at": at,
                "log_url": log_url,
            })
        abort_here = aborted if aborted and aborted["host"] == host else None
        if not failures and not abort_here and not path.exists():
            continue
        failures.sort(key=lambda item: (item["model"], item["quant"], item["backend"], item["concurrency"]))
        report = {"schema_version": 0, "run_date": run_date, "host": host, "failures": failures}
        if abort_here:
            report["aborted"] = {k: v for k, v in abort_here.items() if k != "host"}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2) + "\n")
        written.append(path)
    return written


def annotate(level: str, title: str, message: str) -> None:
    """Surface a line in the GitHub run page; job logs are not readable without signing in."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    text = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level} title={title}::{text}", flush=True)


def utc_now() -> str:
    return datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def git_commit_push(out_paths: Path | list[Path], entry: dict, message: str | None = None) -> None:
    if isinstance(out_paths, Path):
        paths = [out_paths]
    else:
        paths = out_paths
    rel_paths = " ".join(shlex.quote(str(p.relative_to(REPO))) for p in paths)
    sh(f"cd {REPO} && git add {rel_paths}")
    rc = subprocess.run(
        "git diff --cached --quiet", shell=True, cwd=REPO
    ).returncode
    if rc == 0:
        print("[skip] no diff to commit")
        return
    if "npls" in entry:
        suffix = " bs" + ",".join(str(x) for x in entry["npls"])
    else:
        npl = int(entry.get("npl", 1))
        suffix = "" if npl == 1 else f" bs{npl}"
    backend = entry.get("backend", "cuda")
    engine_label = backend if backend in RELEASE_BACKENDS else f"llama.cpp-{backend}"
    msg = message or (
        f"bench({entry['host']}): {entry['model']} {entry['quant']}{suffix} {engine_label}"
    )
    sh(
        f"cd {REPO} && git -c user.name='InferStation Bench Bot' "
        f"-c user.email='actions@inferstation' commit -m {shlex.quote(msg)}"
    )
    attempts = int(os.environ.get("BENCH_GIT_PUSH_ATTEMPTS", "6"))
    last_error = ""
    for attempt in range(1, attempts + 1):
        pull_rc = subprocess.run(
            "git -c user.name='InferStation Bench Bot' "
            "-c user.email='actions@inferstation' "
            "pull --rebase --autostash origin main",
            shell=True, cwd=REPO,
        ).returncode
        if pull_rc != 0:
            last_error = f"git pull --rebase rc={pull_rc}"
            print(f"[{last_error}] attempt {attempt}/{attempts}, aborting rebase")
            subprocess.run("git rebase --abort", shell=True, cwd=REPO)
        else:
            push_rc = subprocess.run(
                "git push origin HEAD:main", shell=True, cwd=REPO,
            ).returncode
            if push_rc == 0:
                return
            last_error = f"git push rc={push_rc}"
            print(f"[{last_error}] attempt {attempt}/{attempts}")
        if attempt < attempts:
            time.sleep(min(2 * attempt, 15))
    raise RuntimeError(f"failed to push benchmark result after {attempts} attempts: {last_error}")


def select(runs: list[dict], flt: str | None) -> list[dict]:
    """Filter runs by a comma-separated key set.

    The minimum test unit is (host, model, quant, backend, bs). Any of these
    axes — or any combination — can be a filter key. Recognized forms:

      <model>                              e.g. qwen3.6-27b
      <quant>                              e.g. BF16, Q4_K_M     (dtype alone)
      <backend>                            e.g. cuda, vulkan, vllm
      bs<N>                                e.g. bs1, bs16        (batch alone)
      <model>:<quant>
      <model>:<backend>
      <quant>:<backend>
      <model>:<quant>:<backend>
      <model>:<quant>:<backend>:bs<N>
      <host>:...                           any of the above prefixed by host
    """
    if not flt:
        return runs
    keys = {k.strip() for k in flt.split(",") if k.strip()}
    out = []
    for r in runs:
        be = r.get("backend", "cuda")
        host = r["host"]
        model = r["model"]
        quant = r["quant"]
        # bs from `npl` (per-bs entry, canonical) or `npls` (legacy grouped).
        if "npls" in r:
            bss = [int(x) for x in r["npls"]]
        else:
            bss = [int(r.get("npl", 1))]
        bs_tags = {f"bs{n}" for n in bss}

        base = {model, quant, be} | bs_tags
        pairs = {
            f"{model}:{quant}",
            f"{model}:{be}",
            f"{quant}:{be}",
        }
        triples_quads = {f"{model}:{quant}:{be}"}
        for bs_tag in bs_tags:
            triples_quads.add(f"{model}:{quant}:{be}:{bs_tag}")
            triples_quads.add(f"{model}:{be}:{bs_tag}")
            triples_quads.add(f"{quant}:{be}:{bs_tag}")
            triples_quads.add(f"{model}:{quant}:{bs_tag}")
        with_host = {f"{host}:{c}" for c in base | pairs | triples_quads}
        candidates = base | pairs | triples_quads | with_host | {host}
        if candidates & keys:
            out.append(r)
    return out

def shard_runs(runs: list[dict], shard_index: int, shard_count: int) -> list[dict]:
    if shard_count <= 1:
        return runs
    if shard_index < 0 or shard_index >= shard_count:
        raise SystemExit(f"invalid shard index {shard_index}; expected 0..{shard_count - 1}")
    return [r for i, r in enumerate(runs) if i % shard_count == shard_index]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--filter",
        default=os.environ.get("BENCH_FILTER", ""),
        help='Comma-separated "<model>:<quant>" or "<model>" entries. Empty = all.',
    )
    ap.add_argument(
        "--scope",
        choices=("representative", "all"),
        default=os.environ.get("BENCH_SCOPE", "all"),
        help="Default run set when --filter is empty. representative is the weekly schedule; all is the full expanded registry.",
    )
    ap.add_argument("--skip-push", action="store_true")
    ap.add_argument("--skip-push-site", action="store_true", help="Do not rsync each completed run to the site host.")
    ap.add_argument("--push-batch-size", type=int, default=int(os.environ.get("BENCH_PUSH_BATCH_SIZE", "1")), help="Commit/push after this many generated result files. Default 1 preserves historical per-run pushes.")
    ap.add_argument("--dry-run", action="store_true", help="Print the selected plan and exit without running benchmarks.")
    ap.add_argument("--keep-models", action="store_true", help="Do not delete model files after the last benchmark referencing them.")
    ap.add_argument("--cleanup-all-models", action="store_true", default=os.environ.get("BENCH_CLEANUP_ALL_MODELS", "false").lower() == "true", help="After the run, remove all registry-managed weekly model artifacts for selected hosts.")
    ap.add_argument("--shard-index", type=int, default=int(os.environ.get("BENCH_SHARD_INDEX", "0")), help="Zero-based shard index for splitting the selected run list across runners.")
    ap.add_argument("--shard-count", type=int, default=int(os.environ.get("BENCH_SHARD_COUNT", "1")), help="Total number of shards for splitting the selected run list across runners.")
    ap.add_argument("--result-host", default=os.environ.get("BENCH_RESULT_HOST", ""), help="Override the public host slug written to result JSONs and filenames without changing execution host config.")
    ap.add_argument("--resume-existing", choices=("none", "date", "any"), default=os.environ.get("BENCH_RESUME_EXISTING", "none"), help="Skip selected runs that already have successful result JSONs. date checks BENCH_RUN_DATE; any checks all dates.")
    ap.add_argument(
        "--image", default=os.environ.get("BENCH_IMAGE", ""),
        help="Override container image for ALL selected runs (e.g. ghcr.io/inferstation/llama-cuda-spark:dev). "
             "Beats both registry.yaml `image:` and the host's default backend image.",
    )
    args = ap.parse_args()
    image_override = args.image or None
    push_site_script = REPO / "scripts" / "push-to-site.sh"

    reg = yaml.safe_load(REGISTRY.read_text())
    expanded_runs = expand_weekly_runs(reg.get("runs", []))
    base_runs = scope_base_runs(expanded_runs, args.scope, args.filter)
    runs = select(base_runs, args.filter)
    runs = shard_runs(runs, args.shard_index, args.shard_count)
    # Run each (host, model, quant) back to back so its artifact is freed before the
    # next is downloaded; the registry order otherwise holds every quant until the
    # second backend pass. Stable sort keeps the in-group order; shard membership is unchanged.
    first_seen: dict[tuple[str, str, str], int] = {}
    for i, r in enumerate(runs):
        first_seen.setdefault((r["host"], r["model"], r["quant"]), i)
    runs.sort(key=lambda r: first_seen[(r["host"], r["model"], r["quant"])])
    if args.result_host:
        runs = [{**r, "result_host": args.result_host} for r in runs]
    if args.resume_existing != "none":
        before = len(runs)
        remaining = []
        skipped = 0
        for r in runs:
            backend = r.get("backend", "cuda")
            host_cfg = dict(HOSTS[r["host"]])
            host_cfg["slug"] = r["host"]
            bcfg = BACKENDS[backend]
            expected_paths = expected_serve_record_paths(r, host_cfg, bcfg)
            if all(has_successful_record(path, args.resume_existing) for path in expected_paths):
                skipped += 1
                continue
            remaining.append(r)
        runs = remaining
        print(f"[resume] skipped {skipped}/{before} run(s) mode={args.resume_existing} date={current_run_date()}")
    if not runs:
        print("nothing to do")
        return 0
    print(f"[plan] {len(runs)} run(s) shard={args.shard_index}/{args.shard_count}:")
    for r in runs:
        bs_disp = r.get("npl") if "npl" in r else (",".join(str(x) for x in r.get("npls", [1])))
        eff_image = image_override or r.get("image") or HOSTS.get(r["host"], {}).get("backends", {}).get(r.get("backend", "cuda"), "<unset>")
        print(f"  - {r['host']} :: {r['model']} :: {r['quant']} ({r.get('backend','cuda')}) bs={bs_disp} image={eff_image}")
    if args.dry_run:
        return 0

    # Release-image engines are measured once per upstream release.
    pending_runs = []
    for r in runs:
        try:
            if release_already_benchmarked(r, image_override):
                print(f"[release-skip] {r['host']} :: {r['model']} :: {r['quant']} ({r['backend']}): "
                      "no new upstream release since the last successful record")
                continue
        except Exception as e:  # noqa: BLE001 - an unreachable registry must not hide the unit
            print(f"[release-check-fail] {r.get('backend')}: {e}; running it", file=sys.stderr)
        pending_runs.append(r)
    runs = pending_runs
    if not runs:
        print("nothing to do")
        return 0

    # Per-(host, model, quant) reference counter. When a key hits zero (after
    # all runs that use that artifact have completed), free the disk.
    refs: dict[tuple[str, str, str], int] = {}
    for r in runs:
        key = (r["host"], r["model"], r["quant"])
        refs[key] = refs.get(key, 0) + 1

    failures: list[tuple[dict, str]] = []
    failed: list[tuple[dict, BaseException, str]] = []
    attempted: list[dict] = []
    aborted: dict | None = None
    pending_paths: list[Path] = []
    unpushed_failures = 0

    def flush_pending(entry: dict) -> None:
        nonlocal pending_paths, unpushed_failures
        if not pending_paths or args.skip_push:
            return
        reports_only = all(FAILURES_DIR in path.parents for path in pending_paths)
        message = f"bench({result_host_of(entry)}): failure report {current_run_date()}" if reports_only else None
        git_commit_push(pending_paths, entry, message)
        pending_paths = []
        unpushed_failures = 0
        if not args.skip_push_site and push_site_script.exists():
            try:
                sh(str(push_site_script))
            except subprocess.CalledProcessError as e:
                print(f"[push-site-fail] batch after {entry['model']}:{entry['quant']}: {e}", file=sys.stderr)

    def record_failures() -> None:
        """Rewrite the failure reports and queue them for the next push."""
        for path in write_failure_reports(attempted, failed, aborted):
            if path not in pending_paths:
                pending_paths.append(path)

    def abort(entry: dict, exc: HostUnusable, not_run: int) -> None:
        nonlocal aborted
        aborted = {
            "host": result_host_of(entry),
            "kind": failure_kind(exc),
            "reason": public_reason(exc),
            "at": utc_now(),
            "not_run": not_run,
        }
        print(f"[abort] {exc}; {not_run} unit(s) not run", file=sys.stderr, flush=True)
        annotate("error", "bench aborted", f"{aborted['host']}: {aborted['reason']} ({not_run} unit(s) not run)")
        record_failures()

    try:
        for host in sorted({r["host"] for r in runs}):
            preflight_host(dict(HOSTS[host], slug=host))
    except HostUnusable as e:
        abort(runs[0], e, len(runs))
        flush_pending(runs[0])
        return 3

    for index, r in enumerate(runs):
        print(f"\n=== {r['model']} :: {r['quant']} on {r['host']} ({r.get('backend','cuda')}) ===")
        attempted.append(r)
        try:
            out_abs_list = run_one_with_retries(r, reg["models"], image_override)
            if not args.skip_push:
                if isinstance(out_abs_list, Path):
                    pending_paths.append(out_abs_list)
                else:
                    pending_paths.extend(out_abs_list)
                if len(pending_paths) >= max(args.push_batch_size, 1):
                    flush_pending(r)
        except HostUnusable as e:
            # Anything measured after this point would be on a degraded host; stop the batch.
            print(f"[fail] {r}: {e}", file=sys.stderr)
            failures.append((r, str(e)))
            failed.append((r, e, utc_now()))
            abort(r, e, len(runs) - index - 1)
            break
        except Exception as e:  # noqa: BLE001
            print(f"[fail] {r}: {e}", file=sys.stderr)
            failures.append((r, str(e)))
            failed.append((r, e, utc_now()))
            unpushed_failures += 1
            record_failures()
            # A run of failures produces no result files; push the report anyway so it survives a crash.
            if unpushed_failures >= max(args.push_batch_size, 1):
                try:
                    flush_pending(r)
                except Exception as push_error:  # noqa: BLE001 - a failed push must not end the batch
                    print(f"[push-fail] failure report after {r['model']}:{r['quant']}: {push_error}", file=sys.stderr)
                    unpushed_failures = 0  # the paths stay pending; try again after the next batch of failures
        # Decrement and clean up when this is the last reference, regardless
        # of success — a broken quant is worth less than 20+ GB of disk.
        key = (r["host"], r["model"], r["quant"])
        refs[key] -= 1
        if refs[key] == 0 and not args.keep_models:
            try:
                host_cfg = dict(HOSTS[r["host"]])
                host_cfg["slug"] = r["host"]
                cleanup_model(host_cfg, r["model"], reg["models"][r["model"]], r["quant"])
            except Exception as e:  # noqa: BLE001
                print(f"[cleanup-fail] {r['model']}:{r['quant']}: {e}", file=sys.stderr)

    record_failures()  # also drops entries of units that succeeded this time
    push_failed = False
    if pending_paths:
        try:
            flush_pending(runs[-1])
        except Exception as push_error:  # noqa: BLE001 - still clean up and report below
            push_failed = True
            print(f"[push-fail] final push of {len(pending_paths)} file(s): {push_error}", file=sys.stderr)
            annotate("error", "bench push failed", f"{len(pending_paths)} result/report file(s) were not pushed: {public_reason(push_error)}")

    if args.cleanup_all_models and not args.keep_models:
        cleaned_hosts = set()
        for r in runs:
            host = r["host"]
            if host in cleaned_hosts:
                continue
            cleaned_hosts.add(host)
            try:
                host_cfg = dict(HOSTS[host])
                host_cfg["slug"] = host
                cleanup_weekly_models(host_cfg, reg["models"])
            except Exception as e:  # noqa: BLE001
                print(f"[cleanup-all-fail] {host}: {e}", file=sys.stderr)

    if failures:
        print(f"\n{len(failures)} failure(s):")
        for r, e in failures:
            print(f"  - {r}: {e}")
        kinds: dict[str, int] = {}
        for _, exc, _ in failed:
            kinds[failure_kind(exc)] = kinds.get(failure_kind(exc), 0) + 1
        by_kind = ", ".join(f"{kind} {count}" for kind, count in sorted(kinds.items(), key=lambda kv: -kv[1]))
        hosts = ", ".join(sorted({result_host_of(r) for r in attempted}))
        annotate(
            "error",
            "bench failuror push_failed es",
            f"{hosts} {current_run_date()}: {len(failed)} of {len(attempted)} unit(s) failed ({by_kind}); "
            f"details in data/failures/{current_run_date()}/",
        )
    if aborted:
        return 3
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
