#!/usr/bin/env bash
# 构建 Linux x86_64 单二进制分发包（在任意装好 Docker 的 Linux 机器执行）
#
#   用法：bash deploy/build_binary.sh
#   产物：dist-install/dbops-linux-x86_64.tar.gz (+ .sha256)
#        包名固定不带版本号；实际版本与源码提交由包内二进制自报（--version / /api/health）。
#
# 说明：在 manylinux2014（CentOS 7 / glibc 2.17）容器内打包，保证
#       RedHat7+ / CentOS7+ / Ubuntu18.04+ 解压即用，无需目标机安装运行时。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${VERSION:-2.7.0}"
IMAGE="${IMAGE:-quay.io/pypa/manylinux2014_x86_64:latest}"
PYINSTALLER_VERSION="${PYINSTALLER_VERSION:-6.22.3}"
NAME="dbops-linux-x86_64"
OUT_DIR="${ROOT_DIR}/dist-install"
STAGE_DIR="${OUT_DIR}/${NAME}"

echo "==> 0/4 发布前门禁（版本一致 + 已提交 + 无旧包干扰）"
CODE_VERSION="$(sed -n 's/.*APP_VERSION = "\([^"]*\)".*/\1/p' \
  "${ROOT_DIR}/backend/app/core/version.py" | head -1)"
FE_VERSION="$(sed -n 's/.*"version": "\([^"]*\)".*/\1/p' \
  "${ROOT_DIR}/frontend/package.json" | head -1)"
if [ -z "${CODE_VERSION}" ] || [ -z "${FE_VERSION}" ]; then
  echo "!! 无法读取代码版本号（backend/app/core/version.py 或 frontend/package.json）" >&2
  exit 1
fi
if [ "${CODE_VERSION}" != "${VERSION}" ] || [ "${FE_VERSION}" != "${VERSION}" ]; then
  echo "!! 版本号不一致，已中止打包：" >&2
  echo "   打包目标 VERSION=${VERSION}" >&2
  echo "   后端 APP_VERSION=${CODE_VERSION}" >&2
  echo "   前端 package.json=${FE_VERSION}" >&2
  echo "   请先同步三处版本号后再打包（避免产出名不副实的安装包）" >&2
  exit 1
fi

if ! git -C "${ROOT_DIR}" rev-parse --git-dir >/dev/null 2>&1; then
  echo "!! 未检测到 .git，无法核对源码提交，已中止打包" >&2
  echo "   上传源码时不要排除 .git（见部署文档 1.3.2），否则无法保证打进包里的就是已提交代码" >&2
  exit 1
fi
# 构建产物（容器内 PyInstaller 写回源码目录）与构建时生成的 build_info.py 不算"未提交改动"，
# 否则上一次打包留下的 backend/build、backend/dist 会阻断本次打包
DIRTY="$(git -C "${ROOT_DIR}" status --porcelain -- backend frontend deploy 2>/dev/null \
  | grep -vE '^\?\? backend/(build|dist)(/|$)' \
  | grep -vE '^\?\? backend/app/core/build_info\.py$' || true)"
if [ -n "${DIRTY}" ] && [ "${ALLOW_DIRTY:-0}" != "1" ]; then
  echo "!! 工作区存在未提交改动，打包产物无法对应到某个提交：" >&2
  echo "${DIRTY}" | sed 's/^/   /' >&2
  echo "   请先提交（git add -A && git commit），或 ALLOW_DIRTY=1 强制打包" >&2
  exit 1
fi
GIT_COMMIT="$(git -C "${ROOT_DIR}" rev-parse --short HEAD)"
echo "    源码提交：${GIT_COMMIT} $(git -C "${ROOT_DIR}" log -1 --pretty=%s)"
# 把提交写进二进制：部署后用 --version / /api/health 即可判断跑的是哪次代码
printf '"""构建信息：由 deploy/build_binary.sh 生成，勿手工修改。"""\n\nBUILD_COMMIT = "%s"\n' \
  "${GIT_COMMIT}" > "${ROOT_DIR}/backend/app/core/build_info.py"

OTHER_PKGS="$(ls -1 "${OUT_DIR}"/*linux-x86_64.tar.gz 2>/dev/null \
  | grep -v "/${NAME}.tar.gz" || true)"
if [ -n "${OTHER_PKGS}" ]; then
  echo "!! 注意：dist-install 中还存有其他安装包（旧命名或历史产物），部署时请勿拿错：" >&2
  echo "${OTHER_PKGS}" | sed 's/^/   /' >&2
fi

echo "==> 1/4 准备前端产物（平台版本 ${VERSION}）"
STATIC_INDEX="${ROOT_DIR}/backend/app/static/index.html"
NEED_FRONTEND=0
if [ ! -f "${STATIC_INDEX}" ]; then
  NEED_FRONTEND=1
elif find "${ROOT_DIR}/frontend/src" "${ROOT_DIR}/frontend/package.json" \
  "${ROOT_DIR}/frontend/vite.config.ts" -newer "${STATIC_INDEX}" -print -quit 2>/dev/null | grep -q .; then
  # 静态产物被 gitignore，不随提交同步；源码比产物新时必须重建，否则会把旧页面打进新包
  echo "    前端源码比 static 产物新，必须重新构建"
  NEED_FRONTEND=1
fi
if [ "${FORCE_FRONTEND:-}" = "1" ]; then NEED_FRONTEND=1; fi
if [ "${FORCE_FRONTEND:-}" = "0" ]; then NEED_FRONTEND=0; fi
if [ "${NEED_FRONTEND}" = "1" ]; then
  if command -v npm >/dev/null 2>&1 && [ -f "${ROOT_DIR}/frontend/package.json" ]; then
    ( cd "${ROOT_DIR}/frontend" \
      && npm ci --no-audit --no-fund --registry "${NPM_REGISTRY:-https://registry.npmmirror.com}" >/dev/null \
      && npx vite build --outDir ../backend/app/static --emptyOutDir )
  else
    echo "!! 需要重新构建前端，但当前机器没有 npm。请在开发机先执行：" >&2
    echo "   cd frontend && npm ci && npx vite build --outDir ../backend/app/static --emptyOutDir" >&2
    exit 1
  fi
fi
if [ ! -f "${STATIC_INDEX}" ]; then
  echo "!! 缺少前端构建产物 backend/app/static/index.html" >&2
  exit 1
fi
FRONTEND_ASSET="$(grep -o 'assets/index-[^"]*\.js' "${STATIC_INDEX}" | head -1 || true)"
echo "    前端主包：${FRONTEND_ASSET:-未知}（部署后应与 /api/health 的 frontend 字段一致）"

echo "==> 2/4 在 ${IMAGE} 容器内打包二进制（glibc 2.17，强制全量重建）"
mkdir -p "${OUT_DIR}"
# 清掉旧构建产物：容器以 root 写回 backend/build、backend/dist，appuser 直接 rm 会 Permission denied
sudo rm -rf "${ROOT_DIR}/backend/build" "${ROOT_DIR}/backend/dist" "${OUT_DIR}/dbops-server"
sudo docker run --rm \
  -v "${ROOT_DIR}/backend:/src" \
  -v "${ROOT_DIR}/deploy:/deploy:ro" \
  -v "${OUT_DIR}:/out" \
  -w /src \
  -e "PYINSTALLER_VERSION=${PYINSTALLER_VERSION}" \
  -e "PYTHON_VERSION=${PYTHON_VERSION:-3.12.10}" \
  -e "MIRROR_BASE=${MIRROR_BASE:-https://mirrors.huaweicloud.com}" \
  -e "EPEL_BASE=${EPEL_BASE:-https://mirrors.aliyun.com/epel/7/x86_64/Packages/o}" \
  -e "VAULT_BASE=${VAULT_BASE:-https://mirrors.aliyun.com/centos-vault/7.9.2009/os/x86_64/Packages}" \
  -e "PIP_INDEX_URL=${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}" \
  -e "PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST:-mirrors.aliyun.com}" \
  "${IMAGE}" bash /deploy/build_in_container.sh
sudo chown "$(id -u):$(id -g)" "${OUT_DIR}/dbops-server"

echo "==> 3/4 组装压缩包"
rm -rf "${STAGE_DIR}"
mkdir -p "${STAGE_DIR}"
mv "${OUT_DIR}/dbops-server" "${STAGE_DIR}/dbops-server"
cp "${ROOT_DIR}/deploy/config.example.yaml" "${STAGE_DIR}/config.yaml"
cp "${ROOT_DIR}/deploy/README-install.md" "${STAGE_DIR}/README.md"
chmod +x "${STAGE_DIR}/dbops-server"

# 产物自证版本 + 提交：包内二进制必须能报出目标版本与本次提交，否则说明打进了旧代码
EXPECT_VERSION="dbops-server ${VERSION} (commit ${GIT_COMMIT})"
PKG_VERSION="$("${STAGE_DIR}/dbops-server" --version 2>/dev/null || true)"
if [ "${PKG_VERSION}" != "${EXPECT_VERSION}" ]; then
  echo "!! 产物版本校验失败：" >&2
  echo "   期望：${EXPECT_VERSION}" >&2
  echo "   实际：${PKG_VERSION:-无法执行}" >&2
  echo "   说明包内代码与本次提交不一致，已中止出包" >&2
  exit 1
fi
echo "    产物自检通过：${PKG_VERSION}"

echo "==> 4/4 生成 tar.gz 与校验和"
tar czf "${OUT_DIR}/${NAME}.tar.gz" -C "${OUT_DIR}" "${NAME}"
( cd "${OUT_DIR}" && sha256sum "${NAME}.tar.gz" > "${NAME}.tar.gz.sha256" )

echo "完成："
ls -lh "${OUT_DIR}/${NAME}.tar.gz" "${OUT_DIR}/${NAME}.tar.gz.sha256"
