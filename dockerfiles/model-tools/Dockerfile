# syntax=docker/dockerfile:1.7

ARG BASE_IMAGE
FROM ${BASE_IMAGE}

USER root

ARG HUGGINGFACE_HUB_VERSION=0.36.0
ARG HF_TRANSFER_VERSION=0.1.9
ARG MODELSCOPE_VERSION=1.35.2

LABEL org.inferstation.model-tools="true" \
      org.inferstation.huggingface-hub.version="${HUGGINGFACE_HUB_VERSION}" \
      org.inferstation.hf-transfer.version="${HF_TRANSFER_VERSION}" \
      org.inferstation.modelscope.version="${MODELSCOPE_VERSION}"

# Keep download tooling isolated from the runtime's Python environment. In
# particular, vLLM images must continue to resolve their original python binary.
RUN export DEBIAN_FRONTEND=noninteractive \
 && apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates python3 python3-venv \
 && rm -rf /var/lib/apt/lists/* \
 && rm -rf /opt/inferstation/model-tools \
 && /usr/bin/python3 -m venv /opt/inferstation/model-tools \
 && /opt/inferstation/model-tools/bin/pip install --no-cache-dir \
      "huggingface-hub[cli,hf_transfer]==${HUGGINGFACE_HUB_VERSION}" \
      "hf-transfer==${HF_TRANSFER_VERSION}" \
      "modelscope==${MODELSCOPE_VERSION}" \
 && ln -sf /opt/inferstation/model-tools/bin/hf /usr/local/bin/hf \
 && ln -sf /opt/inferstation/model-tools/bin/huggingface-cli /usr/local/bin/huggingface-cli \
 && ln -sf /opt/inferstation/model-tools/bin/modelscope /usr/local/bin/modelscope \
 && /opt/inferstation/model-tools/bin/python -c \
      "import huggingface_hub, modelscope; print(huggingface_hub.__version__, modelscope.__version__)" \
 && hf download --help >/dev/null \
 && huggingface-cli download --help >/dev/null \
 && modelscope download --help >/dev/null

# Optional: newer Mesa Vulkan drivers (RADV) from a PPA, for Vulkan images that
# run on Radeon cards. Empty MESA_PPA (the default) leaves the image untouched.
# RADV 26.3 decodes MoE models 21-29% faster for a single request on RDNA4 than
# the 26.2.4 that Ubuntu 26.04 ships (R9700, same llama.cpp binaries, 2026-12-14).
# The PPA is a third-party package source; the version that ended up in the
# image is recorded in the label below and in /opt/inferstation/mesa-vulkan.txt.
# Only images that already carry mesa-vulkan-drivers are accepted, and the ICD
# file the benchmark passes in VK_DRIVER_FILES must still be there afterwards.
ARG MESA_PPA=""
RUN if [ -n "${MESA_PPA}" ]; then \
        export DEBIAN_FRONTEND=noninteractive \
     && dpkg-query -W -f='mesa before: ${Version}\n' mesa-vulkan-drivers \
     && apt-get update \
     && apt-get install -y --no-install-recommends software-properties-common gpg-agent \
     && add-apt-repository -y "${MESA_PPA}" \
     && apt-get update \
     && apt-get install -y --no-install-recommends mesa-vulkan-drivers \
     && apt-get purge -y software-properties-common gpg-agent \
     && apt-get autoremove -y \
     && rm -rf /var/lib/apt/lists/* \
     && test -f /usr/share/vulkan/icd.d/radeon_icd.json \
     && dpkg-query -W -f='${Package} ${Version}\n' mesa-vulkan-drivers > /opt/inferstation/mesa-vulkan.txt \
     && echo "source ${MESA_PPA}" >> /opt/inferstation/mesa-vulkan.txt \
     && cat /opt/inferstation/mesa-vulkan.txt; \
    fi
LABEL org.inferstation.mesa-ppa="${MESA_PPA}"

ENV INFERSTATION_MODEL_TOOLS=/opt/inferstation/model-tools \
     HF_XET_HIGH_PERFORMANCE=1
