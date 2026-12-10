#!/usr/bin/env bash
set -euo pipefail

export ARCHITECT="$(arch)"
export DEBIAN_FRONTEND="noninteractive"
export PIP_INSTALL="python3 -m pip install --no-cache-dir"
export UV_PIP_INSTALL="uv pip install"

### Dependency Versions
CANN_VERSION=""
TORCH_VERSION=""
TORCHVISION_VERSION=""
TORCHAUDIO_VERSION=""
TORCH_NPU_VERSION=""

# Ascend PyPI 源
TORCH_NPU_INDEX_URL="https://ascend.devcloud.huaweicloud.com/pypi/simple/"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --cann-version)
            CANN_VERSION="${2:?--cann-version requires a value}"
            shift 2
            ;;
        *)
            echo "Unknown option: $1"
            echo "Usage: $0 --cann-version <9.2.0|9.3.0>"
            exit 1
            ;;
    esac
done

case "${CANN_VERSION}" in
    "9.2.0")
        TORCH_VERSION="2.13.0"
        TORCHVISION_VERSION="0.28.0"
        TORCHAUDIO_VERSION="2.11.0"
        TORCH_NPU_VERSION="2.13.0"
        ;;
    "9.3.0")
        TORCH_VERSION="2.14.0"
        TORCHVISION_VERSION="0.29.0"
        TORCHAUDIO_VERSION="2.11.1"
        TORCH_NPU_VERSION="2.14.0"
        ;;
    *)
        echo "Unsupported CANN version: ${CANN_VERSION}"
        echo "Supported versions: 9.2.0, 9.3.0"
        exit 1
        ;;
esac

### Install required dependencies
## APT packages
apt update -y && \
apt upgrade -y && \
apt install -y \
    locales \
    ca-certificates \
    build-essential \
    cmake \
    ccache \
    pkg-config \
    zlib1g-dev \
    wget \
    curl \
    zip \
    unzip

## Setup
locale-gen en_US.UTF-8
update-ca-certificates
export LANG=en_US.UTF-8
export LANGUAGE=en_US:en
export LC_ALL=en_US.UTF-8

## Python packages
${PIP_INSTALL} --upgrade pip
${PIP_INSTALL} uv

export UV_NO_CACHE=true
export UV_SYSTEM_PYTHON=true
export UV_INDEX_STRATEGY=unsafe-best-match

${UV_PIP_INSTALL} \
    setuptools \
    wheel \
    packaging \
    ninja \
    build \
    pybind11 \
    pyyaml \
    decorator \
    scipy \
    attrs \
    psutil

### Install PyTorch
## torch
${UV_PIP_INSTALL} \
    "torch==${TORCH_VERSION}" \
    "torchvision==${TORCHVISION_VERSION}" \
    "torchaudio==${TORCHAUDIO_VERSION}" \
    --index-url "${TORCH_CACHE_URL:-https://download.pytorch.org/whl/cpu}" \
    --extra-index-url "${PYPI_CACHE_URL:-https://pypi.org/simple/}"

## torch_npu
# 从 Ascend PyPI 自动选择与 Python 版本和当前架构匹配的 wheel。
${PIP_INSTALL} "torch-npu==${TORCH_NPU_VERSION}" \
    --index-url "${TORCH_NPU_INDEX_URL}"

### Verify installed versions
ACTUAL_TORCH_VERSION="$(
    TORCH_DEVICE_BACKEND_AUTOLOAD=0 \
        python3 -c 'import torch; print(torch.__version__.split("+")[0])'
)"

if [[ "${ACTUAL_TORCH_VERSION}" != "${TORCH_VERSION}" ]]; then
    echo "Torch version mismatch:" >&2
    echo "  expected: ${TORCH_VERSION}" >&2
    echo "  actual:   ${ACTUAL_TORCH_VERSION}" >&2
    exit 1
fi

ACTUAL_TORCH_NPU_VERSION="$(
    TORCH_DEVICE_BACKEND_AUTOLOAD=0 \
        python3 -c 'import torch_npu; print(torch_npu.__version__)'
)"

if [[ "${ACTUAL_TORCH_NPU_VERSION}" != "${TORCH_NPU_VERSION}" ]]; then
    echo "torch-npu version mismatch:" >&2
    echo "  expected: ${TORCH_NPU_VERSION}" >&2
    echo "  actual:   ${ACTUAL_TORCH_NPU_VERSION}" >&2
    exit 1
fi

echo "Installed CANN ${CANN_VERSION} with torch ${ACTUAL_TORCH_VERSION} and torch-npu ${ACTUAL_TORCH_NPU_VERSION}"
