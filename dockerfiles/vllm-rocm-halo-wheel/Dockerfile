# syntax=docker/dockerfile:1.7
# vLLM wheel builder for AMD Strix Halo (gfx1151).
#
# Builds the vLLM C++/HIP extensions ONCE, INCREMENTALLY (a persistent ccache
# lives in a BuildKit cache mount, so it survives across builds), and emits a
# single arch-locked wheel + the resolved runtime requirements, packaged into a
# FROM-scratch image (artefacts only, no OS). The `vllm-rocm-halo` assembler
# then installs that wheel into a clean runtime image in ~2 min with no
# compiler.
#
# The wheel is ABI-locked to (VLLM_TAG, VLLM_BASE, gfx1151, py3.12). Rebuild it
# only when bumping vLLM or the PyTorch/ROCm base image. Same base + only-changed
# sources => ccache makes a rebuild ~5-10 min instead of 30-60 min.
#
# Build (via dockerfiles/build.sh):
#   ./build.sh vllm-rocm-halo-wheel --ref=gfx11 --tag=gfx11-gfx1151 --no-latest

ARG VLLM_BASE=ghcr.io/inferstation/pytorch-rocm-halo:rocm10.2.0-gfx1151
ARG VLLM_REPO=https://github.com/ROCm/vllm.git
ARG VLLM_TAG=gfx11
ARG PYTORCH_ROCM_ARCH=gfx1151
# Optional exact commit on VLLM_TAG (reproducible rebuilds / base-only A/B).
ARG VLLM_COMMIT=

FROM ${VLLM_BASE} AS builder
ARG VLLM_REPO
ARG VLLM_TAG
ARG PYTORCH_ROCM_ARCH
ARG VLLM_COMMIT
# Cache-bust token for the `git clone` layer below. When VLLM_TAG is a moving
# branch (e.g. main) the clone RUN's command text is identical every night, so
# BuildKit caches the FIRST clone forever and the wheel freezes at that commit
# while commit-<sha> tags keep advancing (the freeze bug). daily.sh passes the
# resolved upstream HEAD sha here so the layer re-runs whenever main moves.
ARG CACHEBUST=main

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTORCH_ROCM_ARCH=${PYTORCH_ROCM_ARCH}
ENV VLLM_TARGET_DEVICE=rocm
ENV MAX_JOBS=8
ENV CMAKE_BUILD_PARALLEL_LEVEL=8
ENV ROCM_PATH=/usr/local/lib/python3.12/site-packages/_rocm_sdk_devel
ENV HIP_PATH=/usr/local/lib/python3.12/site-packages/_rocm_sdk_devel
ENV HSA_OVERRIDE_GFX_VERSION=11.5.1
# Route every C / C++ / HIP compile through ccache. The cache itself lives in
# the BuildKit cache mount on the RUN below, so it persists across builds and
# only changed translation units recompile.
ENV CMAKE_C_COMPILER_LAUNCHER=ccache
ENV CMAKE_CXX_COMPILER_LAUNCHER=ccache
ENV CMAKE_HIP_COMPILER_LAUNCHER=ccache
ENV CCACHE_DIR=/root/.cache/ccache

RUN apt-get update && apt-get install -y --no-install-recommends \
    git ca-certificates build-essential ccache curl protobuf-compiler \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/vllm-src
RUN echo "cache-bust: ${CACHEBUST}" \
 && git clone --depth=1 --branch "${VLLM_TAG}" "${VLLM_REPO}" . 2>/dev/null \
 || (git clone "${VLLM_REPO}" . && git fetch --depth=1 origin "${VLLM_TAG}" && git checkout FETCH_HEAD)
RUN if [ -n "${VLLM_COMMIT}" ]; then \
        git fetch --depth=1 origin "${VLLM_COMMIT}" && git checkout --detach FETCH_HEAD \
        && test "$(git rev-parse HEAD)" = "${VLLM_COMMIT}"; \
    fi

# gfx11-branch fix: several csrc files (skinny_gemms_int4.cu and the two
# skinny_gemms_int4_sweep_wvsplitk*.cu variants) call std::in_range, a C++23
# library feature, but the HIP compile path effectively runs at C++17 (torch's
# HIP flags append -std=c++17 after CMake's CMAKE_HIP_STANDARD), so they fail
# with "no member named 'in_range' in namespace 'std'". in_range<int>(x) here is
# just an int-range bounds check on a non-negative stride; replace it with an
# equivalent C++17 expression so the kernels compile on the rocm7.13 base
# unchanged. Scoped to the gfx11 wheel only (main wheel untouched).
# The names are listed one by one on purpose: the replacement only checks the
# upper bound, so each new call has to be read first (the trailing grep fails
# the build on any call not listed). b_row_stride: skinny_gemms_int8.cuh, added
# upstream 2026-12-09 (a9550b1d0c), an int64_t already checked >= K_in.
RUN for value in b_row_stride_bytes group_stride b_row_stride; do \
            for f in $(grep -rl "std::in_range<int>(${value})" csrc/rocm/ 2>/dev/null); do \
                sed -i "s/std::in_range<int>(${value})/(${value} <= static_cast<int64_t>(std::numeric_limits<int>::max()))/" "$f" \
                && (grep -q '#include <limits>' "$f" || sed -i '1i #include <limits>' "$f") \
                && echo "patched std::in_range<int>(${value}) -> C++17 range check in $f"; \
            done; \
        done \
 && ! grep -rn 'std::in_range<int>(' csrc/rocm/

# Build-time toolchain. The PyTorch/ROCm stack comes from VLLM_BASE and is kept
# pinned through /opt/rocm-pytorch-constraints.txt.
RUN uv pip install --system --python python -U \
    packaging 'cmake<4' ninja wheel build 'setuptools>=77.0.3,<80.0.0' setuptools_scm \
    setuptools-rust pybind11 Cython scikit-build-core numba scipy 'huggingface-hub[cli,hf_transfer]'

# requirements/rocm.txt path moved between vllm versions; resolve it and stash a
# copy into /wheels so the assembler can install the exact same runtime deps.
# rocm.txt usually starts with `-r common.txt`, so we copy the WHOLE requirements/
# tree (preserving the relative -r includes) and record which file to use. An
# empty marker if this tag has none, so the assembler's check never fails.
RUN mkdir -p /wheels/requirements; \
    if [ -d requirements ]; then cp -r requirements/. /wheels/requirements/; fi; \
    if   [ -f requirements/rocm.txt ];       then REQ=rocm.txt; \
    elif [ -f requirements/rocm-build.txt ]; then REQ=rocm-build.txt; \
    elif [ -f requirements-rocm.txt ];       then cp requirements-rocm.txt /wheels/requirements/rocm.txt; REQ=rocm.txt; \
    else REQ=""; fi; \
    if [ -n "$REQ" ]; then echo ">>> rocm reqs: requirements/$REQ" && pip install -r "requirements/$REQ" && echo "$REQ" > /wheels/rocm-req-name.txt; \
    else echo ">>> no rocm requirements file in this tag" && : > /wheels/rocm-req-name.txt; fi

# Build the wheel. ccache cache mount = incremental across builds. Pin a PEP440
# version only for a real release tag (vX.Y.Z); for a branch ref (e.g. main)
# leave it to setuptools_scm ("main" is not a valid version -> InvalidVersion).
RUN --mount=type=cache,target=/root/.cache/ccache,id=vllm-halo-ccache,sharing=locked \
    VER="${VLLM_TAG#v}"; \
    case "$VER" in \
      [0-9]*) PIN="SETUPTOOLS_SCM_PRETEND_VERSION=$VER"; \
              echo ">>> pinning vllm wheel version to $VER (release tag ${VLLM_TAG})" ;; \
      *)      PIN=""; \
              echo ">>> VLLM_TAG='${VLLM_TAG}' not a release tag; setuptools_scm derives version from git" ;; \
    esac; \
    env VLLM_TARGET_DEVICE=rocm \
        PYTORCH_ROCM_ARCH=${PYTORCH_ROCM_ARCH} \
        $PIN \
        pip wheel . \
            --no-build-isolation \
            --no-deps \
            -w /wheels \
            --verbose \
 && cp /opt/rocm-pytorch-constraints.txt /constraints.txt \
 && git rev-parse HEAD > /commit.txt \
 && ls -lh /wheels/*.whl \
 && ccache -s

# ---------------- pkg stage: artefacts only (FROM scratch) ----------------
# The whole image is just: the vLLM wheel + the resolved rocm requirements.
# Pulled by the assembler via `COPY --from=<this image>`.
FROM scratch
COPY --from=builder /wheels/ /
COPY --from=builder /constraints.txt /constraints.txt
COPY --from=builder /commit.txt /commit.txt
