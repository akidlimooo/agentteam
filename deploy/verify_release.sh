#!/usr/bin/env bash
# 部署前校验安装包：读出包内二进制的真实版本与提交，防止把旧包当新版部署。
#
#   用法：bash deploy/verify_release.sh dist-install/dbops-linux-x86_64.tar.gz [期望commit] [期望版本]
#   包名不含版本号，版本与提交一律以包内二进制自报为准。
#
# 退出码 0 表示校验通过；非 0 时请勿上传/部署该包。
set -euo pipefail

PKG="${1:?用法: verify_release.sh <tar.gz> [期望commit] [期望版本]}"
EXPECT_COMMIT="${2:-}"
EXPECT="${3:-}"
[ -f "${PKG}" ] || { echo "!! 安装包不存在：${PKG}" >&2; exit 1; }

echo "==> 1/3 校验 SHA256（同目录存在 .sha256 时）"
if [ -f "${PKG}.sha256" ]; then
  ( cd "$(dirname "${PKG}")" && sha256sum -c "$(basename "${PKG}.sha256")" )
else
  echo "    未找到 .sha256，跳过"
fi

echo "==> 2/3 解压并读取包内版本"
TMP="$(mktemp -d "${HOME}/.dbops-verify.XXXXXX")"
trap 'rm -rf "${TMP}"' EXIT
tar xzf "${PKG}" -C "${TMP}"
BIN="$(find "${TMP}" -maxdepth 2 -name dbops-server -type f | head -1 || true)"
[ -n "${BIN}" ] || { echo "!! 包内缺少 dbops-server" >&2; exit 1; }
chmod +x "${BIN}"
ACTUAL="$("${BIN}" --version)"
echo "    包内自报：${ACTUAL}"

if ! [[ "${ACTUAL}" =~ ^dbops-server\ ([0-9]+\.[0-9]+\.[0-9]+)\ \(commit\ ([0-9A-Za-z._-]+)\)$ ]]; then
  echo "!! 无法识别包内版本信息：${ACTUAL}" >&2
  echo "   该包不是由 deploy/build_binary.sh 产出的，请重新打包" >&2
  exit 1
fi
ACTUAL_VER="${BASH_REMATCH[1]}"
ACTUAL_COMMIT="${BASH_REMATCH[2]}"

if [ -n "${EXPECT}" ] && [ "${ACTUAL_VER}" != "${EXPECT}" ]; then
  echo "!! 版本不符：期望 ${EXPECT}，实际 ${ACTUAL_VER}" >&2
  echo "   请确认构建机源码版本后重新执行 deploy/build_binary.sh" >&2
  exit 1
fi

if [ -n "${EXPECT_COMMIT}" ] && [ "${ACTUAL_COMMIT}" != "${EXPECT_COMMIT}" ]; then
  echo "!! 提交不符：期望 ${EXPECT_COMMIT}，实际 ${ACTUAL_COMMIT}" >&2
  echo "   说明该包不是由目标提交构建，请核对构建机 git log -1 后重打" >&2
  exit 1
fi
echo "    版本 ${ACTUAL_VER} / 提交 ${ACTUAL_COMMIT} 校验通过"

echo "==> 3/3 包内文件"
find "${TMP}" -maxdepth 2 -type f | sed "s|${TMP}||" | sort

echo "校验通过：${PKG}"
