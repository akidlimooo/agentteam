#!/usr/bin/env bash
# 2.6 稳定性取证脚本（只读采集，输出单个 tar.gz）
#
# 用途：生产环境出现「进程存活但接口全部超时」时，第一时间采集应用/系统/数据库证据。
# 特点：所有采集命令失败均不中断，失败原因记录到 README.txt；不改动任何生产数据。
#
# 用法示例：
#   bash collect_diagnostics.sh --service-name dbops --pid 12345 \
#        --pg-dsn "postgresql://postgres@127.0.0.1:5432/dbops" --since "-6h" --out /tmp/dbops-diag
#   bash collect_diagnostics.sh --dry-run --out /tmp/dbops-diag-dry   # 只打印采集命令，便于校验脚本
#
# 参数：
#   --service-name  systemd 服务名（使用 systemctl/journalctl 时必填）
#   --pid           应用进程 PID（采集 fd 数与 py-spy 堆栈）
#   --pg-dsn        PostgreSQL 连接串（psql 采集 pg_stat_activity 等）
#   --since         journalctl/docker logs 起始时间，默认 -6h
#   --health-url    健康检查地址，默认 http://127.0.0.1:8080/api/health
#   --out           输出目录（默认 dbops-diag-<时间戳>），脚本会额外生成同名 .tar.gz
#   --dry-run       只打印将执行的命令并在输出目录写入占位文件

set -uo pipefail

SERVICE_NAME=""
APP_PID=""
PG_DSN="${DBOPS_DATABASE_URL:-}"
SINCE="-6h"
HEALTH_URL="http://127.0.0.1:8080/api/health"
OUT=""
DRY_RUN=0

usage() {
    sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'
    exit 0
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --service-name) SERVICE_NAME="${2:-}"; shift 2 ;;
        --pid) APP_PID="${2:-}"; shift 2 ;;
        --pg-dsn) PG_DSN="${2:-}"; shift 2 ;;
        --since) SINCE="${2:-}"; shift 2 ;;
        --health-url) HEALTH_URL="${2:-}"; shift 2 ;;
        --out) OUT="${2:-}"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage ;;
        *) echo "未知参数: $1" >&2; usage ;;
    esac
done

STAMP="$(date +%Y%m%d-%H%M%S)"
OUT_DIR="${OUT:-dbops-diag-${STAMP}}"
mkdir -p "${OUT_DIR}/app" "${OUT_DIR}/system" "${OUT_DIR}/db" "${OUT_DIR}/appmetrics" "${OUT_DIR}/backup"
README="${OUT_DIR}/README.txt"
: > "${README}"

note() { echo "$*" >> "${README}"; }

# run <输出文件> <说明> <命令...>
run() {
    local target="$1"; shift
    local desc="$1"; shift
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        note "[dry-run] ${desc} :: $*"
        echo "(dry-run) $*" > "${target}"
        return 0
    fi
    if "$@" > "${target}" 2>&1; then
        note "[ok]   ${desc}"
    else
        note "[fail] ${desc}（命令: $*，详见 ${target}）"
    fi
}

have() { command -v "$1" > /dev/null 2>&1; }

note "采集时间: $(date '+%Y-%m-%d %H:%M:%S %z')"
note "输出目录: ${OUT_DIR}"
note "service=${SERVICE_NAME:-<未指定>} pid=${APP_PID:-<未指定>} since=${SINCE}"
note "pg_dsn=${PG_DSN:-<未指定>} health_url=${HEALTH_URL}"
note "dry_run=${DRY_RUN}"
note "----------------------------------------"

# ---------- 1. 应用日志 ----------
if [[ -n "${SERVICE_NAME}" ]] && have journalctl; then
    run "${OUT_DIR}/app/journalctl.log" "journalctl -u ${SERVICE_NAME}" \
        journalctl -u "${SERVICE_NAME}" --since "${SINCE}" --no-pager
elif have docker; then
    # 容器部署：按容器名包含服务名自动探测
    container="$(docker ps --format '{{.Names}}' 2>/dev/null | grep -i "${SERVICE_NAME:-dbops}" | head -n1)"
    if [[ -n "${container}" ]]; then
        run "${OUT_DIR}/app/docker.log" "docker logs ${container}" \
            docker logs --since "${SINCE}" "${container}"
    else
        note "[fail] 未找到匹配的 docker 容器（service-name=${SERVICE_NAME:-dbops}）"
    fi
else
    note "[fail] 未找到 journalctl/docker，跳过应用日志采集"
fi

# ---------- 2. 系统日志与资源 ----------
have dmesg && run "${OUT_DIR}/system/dmesg.txt" "dmesg OOM/hung task" \
    bash -c "dmesg -T 2>/dev/null | tail -300"
run "${OUT_DIR}/system/free.txt" "free -m" bash -c "free -m 2>/dev/null || vm_stat"
run "${OUT_DIR}/system/top.txt" "top -b -n1" bash -c "top -b -n1 2>/dev/null | head -60"
run "${OUT_DIR}/system/vmstat.txt" "vmstat 1 5" bash -c "vmstat 1 5 2>/dev/null"
have iostat && run "${OUT_DIR}/system/iostat.txt" "iostat -x 1 3" iostat -x 1 3
have ss && run "${OUT_DIR}/system/sockets.txt" "ss 连接统计" bash -c "ss -s; echo '--- established ---'; ss -tnp state established 2>/dev/null | head -100"
have uptime && run "${OUT_DIR}/system/uptime.txt" "uptime/load" uptime

# ---------- 3. 进程信息 ----------
if [[ -n "${APP_PID}" ]]; then
    run "${OUT_DIR}/app/fd_count.txt" "进程 fd 数" bash -c "ls /proc/${APP_PID}/fd 2>/dev/null | wc -l"
    run "${OUT_DIR}/app/status.txt" "进程 /proc/${APP_PID}/status" bash -c "cat /proc/${APP_PID}/status 2>/dev/null"
    if have py-spy; then
        run "${OUT_DIR}/app/pyspy_dump.txt" "py-spy dump" py-spy dump --pid "${APP_PID}"
    else
        note "[fail] 未安装 py-spy，无法采集 Python 堆栈；建议 pip install py-spy 后重试"
    fi
else
    note "[info] 未指定 --pid，跳过进程 fd/堆栈采集"
fi

# ---------- 4. 应用指标 ----------
if have curl; then
    run "${OUT_DIR}/appmetrics/health.json" "GET ${HEALTH_URL}" \
        curl -sS -m 10 "${HEALTH_URL}"
else
    note "[fail] 未找到 curl，跳过健康接口采集"
fi

# ---------- 5. 数据库侧 ----------
if [[ -n "${PG_DSN}" ]] && have psql; then
    run "${OUT_DIR}/db/pg_stat_activity.txt" "pg_stat_activity 会话快照" \
        psql "${PG_DSN}" -A -F $'\t' -c \
        "SELECT pid, usename, application_name, state, wait_event_type, wait_event, now()-query_start AS query_age, left(query, 300) AS query FROM pg_stat_activity ORDER BY query_start NULLS LAST;"
    run "${OUT_DIR}/db/pg_stat_database.txt" "pg_stat_database" \
        psql "${PG_DSN}" -A -F $'\t' -c \
        "SELECT datname, numbackends, xact_commit, xact_rollback, blks_read, blks_hit, temp_files, temp_bytes, deadlocks FROM pg_stat_database;"
    run "${OUT_DIR}/db/pg_locks.txt" "pg_locks 锁等待" \
        psql "${PG_DSN}" -A -F $'\t' -c \
        "SELECT locktype, mode, granted, pid, relation::regclass AS relation FROM pg_locks ORDER BY granted, pid;"
    run "${OUT_DIR}/db/pg_settings.txt" "慢查询与连接配置" \
        psql "${PG_DSN}" -A -F $'\t' -c \
        "SELECT name, setting, unit FROM pg_settings WHERE name IN ('max_connections','shared_buffers','work_mem','log_min_duration_statement','log_directory','log_filename','statement_timeout','idle_in_transaction_session_timeout');"
    run "${OUT_DIR}/db/backups.txt" "最近备份记录" \
        psql "${PG_DSN}" -A -F $'\t' -c \
        "SELECT id, filename, size_bytes, includes_detail, kind, created_at FROM backups ORDER BY id DESC LIMIT 20;"
elif [[ -n "${PG_DSN}" ]]; then
    note "[fail] 未找到 psql，跳过数据库采集"
else
    note "[info] 未指定 --pg-dsn，跳过数据库采集"
fi

# ---------- 6. 备份目录 ----------
if [[ -d "./data/backups" ]]; then
    run "${OUT_DIR}/backup/files.txt" "备份目录文件列表" bash -c "ls -lh --time-style=long-iso ./data/backups 2>/dev/null"
else
    note "[info] 未发现 ./data/backups 目录，跳过备份文件采集"
fi

# ---------- 7. 打包 ----------
note "----------------------------------------"
note "采集完成。失败项请按 README 提示人工补采。"
if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] 输出目录: ${OUT_DIR}（未打包）"
    exit 0
fi
tar czf "${OUT_DIR}.tar.gz" -C "$(dirname "${OUT_DIR}")" "$(basename "${OUT_DIR}")" 2>/dev/null \
    && echo "取证包: ${OUT_DIR}.tar.gz" \
    || echo "取证包打包失败，请直接收集目录: ${OUT_DIR}"
