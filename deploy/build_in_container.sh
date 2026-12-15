#!/usr/bin/env bash
# 在 manylinux2014（CentOS 7 / glibc 2.17）容器内执行：准备 Python 并打包单文件二进制
#
# 为什么不用容器自带的 /opt/python：
#   它们未以 --enable-shared 编译，PyInstaller 无法在 Linux 上静态链接 Python。
# 因此这里从源码编译 CPython（含共享库）+ OpenSSL 1.1.1，
# 并把下载源默认指向国内镜像，避免外网不可达导致构建失败。
set -euo pipefail

PYINSTALLER_VERSION="${PYINSTALLER_VERSION:-6.22.3}"
PYTHON_VERSION="${PYTHON_VERSION:-3.12.10}"
MIRROR_BASE="${MIRROR_BASE:-https://mirrors.huaweicloud.com}"
EPEL_BASE="${EPEL_BASE:-https://mirrors.aliyun.com/epel/7/x86_64/Packages/o}"
VAULT_BASE="${VAULT_BASE:-https://mirrors.aliyun.com/centos-vault/7.9.2009/os/x86_64/Packages}"
OPENSSL11_VER="${OPENSSL11_VER:-1.1.1k-7.el7}"
# manylinux2014 镜像只带 zlib 头文件，其余开发头文件按需从 CentOS 7 vault 补齐
EXTRA_DEVEL_RPMS="${EXTRA_DEVEL_RPMS:-libffi-devel-3.0.13-19.el7.x86_64.rpm bzip2-devel-1.0.6-13.el7.x86_64.rpm xz-devel-5.2.2-1.el7.x86_64.rpm ncurses-devel-5.9-14.20130511.el7_4.x86_64.rpm readline-devel-6.2-11.el7.x86_64.rpm sqlite-devel-3.7.17-8.el7_7.1.x86_64.rpm gdbm-devel-1.10-8.el7.x86_64.rpm libuuid-devel-2.23.2-65.el7.x86_64.rpm}"
PIP_INDEX_URL="${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}"
PIP_TRUSTED_HOST="${PIP_TRUSTED_HOST:-mirrors.aliyun.com}"
PREFIX_PY="/opt/py312"
PREFIX_SSL="/opt/openssl11sdk"

download() {  # download <url> <dest>
  local url="$1" dest="$2"
  for i in 1 2 3 4 5; do
    if curl -fsSL --retry 2 --retry-delay 3 -m 600 "$url" -o "$dest" && [ -s "$dest" ]; then
      # 镜像站对不存在的路径可能返回 200 + HTML，这里用 gzip/rpm 魔数兜底
      magic="$(head -c 4 "$dest" | od -An -tx1 | tr -d ' \n')"
      case "$magic" in
        1f8b*) return 0 ;;        # gzip
        edabeedb*) return 0 ;;    # rpm
      esac
      echo "    下载内容不是有效压缩包，重试 ${i}/5：${url}"
    else
      echo "    下载失败，重试 ${i}/5：${url}"
    fi
    sleep 5
  done
  echo "!! 无法下载 ${url}" >&2
  return 1
}

if [ ! -x "${PREFIX_PY}/bin/python3" ]; then
  echo "==> 补齐 CPython 编译所需的开发头文件"
  for rpm in ${EXTRA_DEVEL_RPMS}; do
    download "${VAULT_BASE}/${rpm}" "/tmp/${rpm}"
  done
  rpm -Uvh --replacepkgs /tmp/libffi-devel-*.rpm /tmp/bzip2-devel-*.rpm /tmp/xz-devel-*.rpm \
      /tmp/ncurses-devel-*.rpm /tmp/readline-devel-*.rpm /tmp/sqlite-devel-*.rpm \
      /tmp/gdbm-devel-*.rpm /tmp/libuuid-devel-*.rpm >/dev/null 2>&1 \
    || rpm -Uvh --replacepkgs --nodeps /tmp/libffi-devel-*.rpm /tmp/bzip2-devel-*.rpm \
      /tmp/xz-devel-*.rpm /tmp/ncurses-devel-*.rpm /tmp/readline-devel-*.rpm \
      /tmp/sqlite-devel-*.rpm /tmp/gdbm-devel-*.rpm /tmp/libuuid-devel-*.rpm >/dev/null

  echo "==> 安装 OpenSSL 1.1.1（CentOS 7 自带 1.0.2 不满足 CPython 3.12）"
  # 仅构建期依赖；产物由 PyInstaller 打包 libssl/libcrypto 副本，目标机无需安装
  if [ ! -f /usr/lib64/libssl.so.1.1 ]; then
    for pkg in "openssl11-${OPENSSL11_VER}" "openssl11-libs-${OPENSSL11_VER}" "openssl11-devel-${OPENSSL11_VER}"; do
      download "${EPEL_BASE}/${pkg}.x86_64.rpm" "/tmp/${pkg}.rpm"
    done
    rpm -Uvh --replacepkgs /tmp/openssl11-*.rpm >/dev/null 2>&1 \
      || rpm -Uvh --replacepkgs --nodeps /tmp/openssl11-*.rpm >/dev/null
  fi
  mkdir -p "${PREFIX_SSL}/lib" "${PREFIX_SSL}/include"
  ln -sfn /usr/include/openssl11/openssl "${PREFIX_SSL}/include/openssl"
  ln -sfn /usr/lib64/libssl.so.1.1 "${PREFIX_SSL}/lib/libssl.so"
  ln -sfn /usr/lib64/libcrypto.so.1.1 "${PREFIX_SSL}/lib/libcrypto.so"
  echo "/usr/lib64" > /etc/ld.so.conf.d/dbops-openssl.conf && ldconfig

  echo "==> 编译 CPython ${PYTHON_VERSION}（--enable-shared）"
  download "${MIRROR_BASE}/python/${PYTHON_VERSION}/Python-${PYTHON_VERSION}.tgz" /tmp/python.tgz
  mkdir -p /tmp/python-src && tar xzf /tmp/python.tgz -C /tmp/python-src --strip-components=1
  ( cd /tmp/python-src \
    && ./configure \
         --prefix="${PREFIX_PY}" \
         --enable-shared \
         --with-openssl="${PREFIX_SSL}" \
         --with-openssl-rpath=auto \
         --with-ensurepip=install \
         LDFLAGS="-Wl,-rpath,${PREFIX_PY}/lib" >/dev/null \
    && make -j"$(nproc)" >/dev/null \
    && make install >/dev/null )
  echo "${PREFIX_PY}/lib" > /etc/ld.so.conf.d/dbops-python.conf && ldconfig
  "${PREFIX_PY}/bin/python3" -c 'import sys, ssl, sysconfig; print("python", sys.version.split()[0], "shared=", sysconfig.get_config_var("Py_ENABLE_SHARED"), "openssl=", ssl.OPENSSL_VERSION)'
else
  echo "==> 复用已编译的 CPython ${PREFIX_PY}"
fi

echo "==> 安装依赖并打包"
rm -rf /tmp/venv
"${PREFIX_PY}/bin/python3" -m venv /tmp/venv
# shellcheck disable=SC1091
source /tmp/venv/bin/activate
python -m pip install --quiet --upgrade pip \
  --index-url "${PIP_INDEX_URL}" --trusted-host "${PIP_TRUSTED_HOST}"
python -m pip install --quiet -r /src/requirements.txt "pyinstaller==${PYINSTALLER_VERSION}" \
  --index-url "${PIP_INDEX_URL}" --trusted-host "${PIP_TRUSTED_HOST}"

cd /src
python -m PyInstaller --clean --noconfirm --distpath /src/dist --workpath /src/build app.spec

# 记录 glibc 依赖上限，便于验收核对（不阻塞构建）
echo "==> 产物的动态库依赖"
ldd /src/dist/dbops-server || true

cp /src/dist/dbops-server /out/dbops-server
chmod +x /out/dbops-server
echo "==> 打包完成：$(du -h /out/dbops-server | cut -f1)"
