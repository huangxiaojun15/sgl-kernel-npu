ARG BASE_IMAGE
FROM ${BASE_IMAGE} AS build

ARG CANN_VERSION
ARG ARCH_VERSION
ARG BUILD_JOBS

WORKDIR /app

# 等价原 workflow 的 "Install dependency" 步骤（先拷脚本，隔离源码变更对缓存的影响）
COPY scripts/npu_ci_install_dependency.sh /app/scripts/
RUN bash scripts/npu_ci_install_dependency.sh --cann-version "$CANN_VERSION"

# 全量源码（含 third_party 子模块与 restore-third-party 恢复的缓存单元）
COPY . /app

# 等价原 workflow 的 "Build SGL-Kernel-NPU" 步骤。
# release_kernel.sh 以 login shell 载入 CANN 环境（与 job 容器行为一致）。
RUN bash .github/scripts/release_kernel.sh python3 setup.py \
      --arch-version "$ARCH_VERSION" --ops all --artifact wheel \
      --jobs "$BUILD_JOBS"


# 导出构建时 torch/python 版本，供 job 侧 Pack 步骤命名 zip（job 容器不装 torch）
RUN TORCH_VERSION="$(TORCH_DEVICE_BACKEND_AUTOLOAD=0 python3 -c \
      'import torch; print(torch.__version__.split("+")[0])')" && \
    PYTHON_VERSION="$(python3 -c 'import platform; print(platform.python_version())' | \
      awk -F. '{print $1$2}')" && \
    printf 'TORCH_VERSION=%s\nPYTHON_VERSION=%s\n' "$TORCH_VERSION" "$PYTHON_VERSION" \
      > /app/output/build_info.txt

# 只导出产物目录（含 whl 与 build_info.txt）
FROM scratch AS artifacts
COPY --from=build /app/output/ /output/
