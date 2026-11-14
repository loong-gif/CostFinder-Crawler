#!/bin/sh
# 自托管 Firecrawl 加上 /v2/monitor：在官方镜像的编译结果上打补丁（patches/），不改上游源码、不重新编译。
# 监控主机的 docker 跑在 WSL1：容器必须 --privileged 且使用 host 网络才能启动，docker build 的 RUN 步骤因此无法执行，
# 所以在特权容器里打补丁，再 docker commit 成镜像。
#   patches/dist/          作用于 /app/dist/src（Firecrawl 编译结果）
#   patches/node_modules/  作用于 @google-cloud/storage 7.21.0 的 build/cjs/src
# 基础镜像固定到摘要：补丁按这个版本生成，换版本时重新生成补丁；任一补丁打不上即失败退出。
# 用法（在部署目录内，以 root 运行）：sh build.sh <镜像标签>
set -eu
BASE_IMAGE=ghcr.io/firecrawl/firecrawl@sha256:1b223ef18d410f67615f32ccaa3dcedfc26af4286f096247bddca3b624545e63
TAG=$1
HERE=$(cd "$(dirname "$0")" && pwd)
NAME=costfinder-firecrawl-patch
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run --privileged --network host --name "$NAME" -v "$HERE/patches:/costfinder-patches" --entrypoint sh "$BASE_IMAGE" -euxc '
cd /app/dist/src
for patch_file in /costfinder-patches/dist/*.patch; do patch -p1 --forward --batch < "$patch_file"; done
cd "$(readlink -f /app/node_modules/@google-cloud/storage)/build/cjs/src"
for patch_file in /costfinder-patches/node_modules/*.patch; do patch -p1 --forward --batch < "$patch_file"; done
'
# 恢复官方镜像的入口、启动命令与工作目录（docker run --entrypoint 改过的不能带进镜像）
docker commit \
  --change "ENTRYPOINT $(docker image inspect "$BASE_IMAGE" --format '{{json .Config.Entrypoint}}')" \
  --change "CMD $(docker image inspect "$BASE_IMAGE" --format '{{json .Config.Cmd}}')" \
  --change "WORKDIR $(docker image inspect "$BASE_IMAGE" --format '{{.Config.WorkingDir}}')" \
  "$NAME" "$TAG"
docker rm -f "$NAME" >/dev/null
