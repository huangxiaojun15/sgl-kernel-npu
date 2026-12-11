#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

INPUT_PATHS=(
    "build.sh"
    "CMakeLists.txt"
    "cmake"
    "csrc/deepep"
    "csrc/deepep_cmake_build.sh"
    "python/deep_ep"
    "scripts/npu_ci_install_dependency.sh"
    "scripts/prepare_deepep_in_container.sh"
    "$@"
)

BUILD_HASH="$(
    find "${INPUT_PATHS[@]}" -type f -not -path '*/.*' -print0 2>/dev/null |
        LC_ALL=C sort -z |
        while IFS= read -r -d '' file; do
            printf '%s\0' "${file#./}"
            sha256sum "${file}"
        done |
        sha256sum |
        awk '{print $1}'
)"

echo "hash=${BUILD_HASH}"
