#!/usr/bin/env bash
# ==============================================================================
# Site Spider 部署与启停管理脚本 (macOS / Linux 通用)
#
# 用法:
#   ./desploy.sh start              启动服务（后台运行）
#   ./desploy.sh stop               停止服务
#   ./desploy.sh restart            重启服务
#   ./desploy.sh status             查看运行状态与健康检查
#   ./desploy.sh pull [branch]      拉取最新 Git 代码
#   ./desploy.sh deploy [branch]    一键发布（拉取代码 + 更新依赖 + 重启服务）
#   ./desploy.sh logs [n]           查看日志（不传 n 则 tail -f 实时跟踪）
#   ./desploy.sh help               显示帮助信息
#
# 可选环境变量覆盖:
#   PYTHON_BIN=/usr/bin/python3     指定 Python 解释器
#   GIT_REMOTE=origin               指定 Git 远程名
#   GIT_BRANCH=main                 指定默认拉取分支
#   INSTALL_DEPS=1                  deploy 时自动执行 pip install -r requirements.txt
# ==============================================================================

set -euo pipefail

APP_NAME="site_spider"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${APP_DIR}/.env"
ENV_EXAMPLE="${APP_DIR}/.env.example"
RUN_SCRIPT="${APP_DIR}/run.py"
REQ_FILE="${APP_DIR}/requirements.txt"

LOG_DIR="${APP_DIR}/logs"
PID_FILE="${LOG_DIR}/${APP_NAME}.pid"
LOG_FILE="${LOG_DIR}/server.log"

GIT_REMOTE="${GIT_REMOTE:-origin}"
GIT_BRANCH="${GIT_BRANCH:-}"
INSTALL_DEPS="${INSTALL_DEPS:-0}"

# ---------------- 日志输出工具 ----------------
log_info()  { printf '\033[36m[INFO]\033[0m  %s\n' "$*"; }
log_ok()    { printf '\033[32m[OK]\033[0m    %s\n' "$*"; }
log_warn()  { printf '\033[33m[WARN]\033[0m  %s\n' "$*"; }
log_err()   { printf '\033[31m[ERROR]\033[0m %s\n' "$*" >&2; }

# ---------------- 配置与运行环境检测 ----------------
read_env_val() {
  local key="$1"
  local default_val="$2"
  local val=""
  if [[ -f "${ENV_FILE}" ]]; then
    val="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "${ENV_FILE}" | tail -n 1 | cut -d '=' -f 2- || true)"
    # 去除行尾注释、首尾空白与引号
    val="$(printf '%s' "${val}" | sed -E 's/[[:space:]]+#.*$//; s/^[[:space:]]+//; s/[[:space:]]+$//; s/^["'\'']//; s/["'\'']$//')"
  fi
  if [[ -n "${val}" ]]; then
    printf '%s' "${val}"
  else
    printf '%s' "${default_val}"
  fi
}

ensure_env_file() {
  if [[ ! -f "${ENV_FILE}" && -f "${ENV_EXAMPLE}" ]]; then
    cp "${ENV_EXAMPLE}" "${ENV_FILE}"
    log_warn "未检测到 .env，已自动从 .env.example 复制生成: ${ENV_FILE}"
  fi
}

detect_python() {
  if [[ -n "${PYTHON_BIN:-}" ]]; then
    if [[ -x "${PYTHON_BIN}" ]] || command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
      printf '%s' "${PYTHON_BIN}"
      return 0
    fi
    log_err "指定的 PYTHON_BIN 不可执行: ${PYTHON_BIN}"
    exit 1
  fi

  if [[ -x "${APP_DIR}/.venv/bin/python" ]]; then
    printf '%s' "${APP_DIR}/.venv/bin/python"
  elif [[ -x "${APP_DIR}/venv/bin/python" ]]; then
    printf '%s' "${APP_DIR}/venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    command -v python3
  else
    log_err "未找到 python3，请先安装 Python 3.9+ 或通过 PYTHON_BIN 指定路径"
    exit 1
  fi
}

get_app_host() { read_env_val "APP_HOST" "127.0.0.1"; }
get_app_port() { read_env_val "APP_PORT" "8765"; }

get_probe_host() {
  local host
  host="$(get_app_host)"
  if [[ "${host}" == "0.0.0.0" || "${host}" == "::" ]]; then
    printf '127.0.0.1'
  else
    printf '%s' "${host}"
  fi
}

# ---------------- 进程管理辅助 ----------------
is_pid_running() {
  local pid="$1"
  [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null
}

get_running_pid() {
  if [[ -f "${PID_FILE}" ]]; then
    local pid
    pid="$(tr -d '[:space:]' < "${PID_FILE}" 2>/dev/null || true)"
    if is_pid_running "${pid}"; then
      printf '%s' "${pid}"
      return 0
    fi
  fi
  return 1
}

find_orphan_pids() {
  # 查找未记录在 PID 文件中但正在运行当前项目 run.py 的残留进程
  ps aux | awk -v script="${RUN_SCRIPT}" '$0 ~ script && $0 !~ /awk/ {print $2}' || true
}

health_check() {
  local probe_host port url
  probe_host="$(get_probe_host)"
  port="$(get_app_port)"
  url="http://${probe_host}:${port}/api/config"

  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 2 "${url}" >/dev/null 2>&1
    return $?
  fi

  local py
  py="$(detect_python)"
  "${py}" -c "import urllib.request; urllib.request.urlopen('${url}', timeout=2)" >/dev/null 2>&1
}

# ---------------- 核心子命令 ----------------
cmd_pull() {
  local branch="${1:-${GIT_BRANCH}}"
  cd "${APP_DIR}"

  if [[ ! -d "${APP_DIR}/.git" ]] && ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    log_err "当前目录不是 Git 仓库，无法拉取代码: ${APP_DIR}"
    log_info "如需接入 Git，请先执行: git init && git remote add origin <仓库地址>"
    exit 1
  fi

  if [[ -z "${branch}" ]]; then
    branch="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    if [[ -z "${branch}" || "${branch}" == "HEAD" ]]; then
      branch="main"
    fi
  fi

  if [[ -n "$(git status --porcelain 2>/dev/null || true)" ]]; then
    log_warn "检测到本地存在未提交修改，建议先 commit 或 stash 以免拉取冲突。"
  fi

  log_info "正在拉取代码: remote=${GIT_REMOTE}, branch=${branch} ..."
  git fetch "${GIT_REMOTE}" "${branch}"
  git pull --ff-only "${GIT_REMOTE}" "${branch}"
  log_ok "代码拉取完成 (当前提交: $(git rev-parse --short HEAD))"
}

install_dependencies() {
  local py
  py="$(detect_python)"
  if [[ -f "${REQ_FILE}" ]]; then
    log_info "正在检查/安装依赖 (${REQ_FILE}) ..."
    if "${py}" -m pip install -r "${REQ_FILE}"; then
      log_ok "依赖安装/校验完成"
    else
      log_warn "依赖安装失败（核心功能零依赖仍可正常运行，仅 summary.xlsx 需要 openpyxl）"
    fi
  fi
}

cmd_start() {
  ensure_env_file
  mkdir -p "${LOG_DIR}"

  local existing_pid
  if existing_pid="$(get_running_pid)"; then
    log_warn "${APP_NAME} 已在运行中 (PID=${existing_pid})，监听 http://$(get_app_host):$(get_app_port)/"
    return 0
  fi

  local py host port
  py="$(detect_python)"
  host="$(get_app_host)"
  port="$(get_app_port)"

  # 检查端口是否被其他进程占用
  if command -v lsof >/dev/null 2>&1; then
    local port_pid
    port_pid="$(lsof -tiTCP:"${port}" -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
    if [[ -n "${port_pid}" ]]; then
      log_err "端口 ${port} 已被其他进程占用 (PID=${port_pid})，请先释放端口或修改 .env 中的 APP_PORT"
      exit 1
    fi
  fi

  log_info "正在后台启动 ${APP_NAME} ..."
  log_info "Python: ${py}"
  log_info "日志  : ${LOG_FILE}"

  cd "${APP_DIR}"
  nohup "${py}" "${RUN_SCRIPT}" >> "${LOG_FILE}" 2>&1 < /dev/null &
  local pid=$!
  echo "${pid}" > "${PID_FILE}"

  # 等待服务监听并做健康检查（最多 6 秒）
  local i=0
  while (( i < 30 )); do
    if ! is_pid_running "${pid}"; then
      rm -f "${PID_FILE}"
      log_err "${APP_NAME} 启动失败，进程已退出。最近日志如下："
      tail -n 30 "${LOG_FILE}" || true
      exit 1
    fi
    if health_check; then
      log_ok "${APP_NAME} 启动成功！(PID=${pid})"
      log_ok "访问地址: http://${host}:${port}/"
      return 0
    fi
    sleep 0.2
    (( i += 1 ))
  done

  if is_pid_running "${pid}"; then
    log_warn "${APP_NAME} 进程已启动 (PID=${pid})，但健康检查暂未响应，请通过 ./desploy.sh logs 查看日志"
    return 0
  fi

  rm -f "${PID_FILE}"
  log_err "${APP_NAME} 启动超时失败"
  exit 1
}

cmd_stop() {
  local pid=""
  if pid="$(get_running_pid)"; then
    log_info "正在停止 ${APP_NAME} (PID=${pid}) ..."
    kill -TERM "${pid}" 2>/dev/null || true

    local i=0
    while (( i < 40 )); do
      if ! is_pid_running "${pid}"; then
        rm -f "${PID_FILE}"
        log_ok "${APP_NAME} 已停止 (PID=${pid})"
        return 0
      fi
      sleep 0.25
      (( i += 1 ))
    done

    log_warn "进程未在 10 秒内响应 SIGTERM，执行强制停止 (SIGKILL) ..."
    kill -KILL "${pid}" 2>/dev/null || true
    rm -f "${PID_FILE}"
    log_ok "${APP_NAME} 已强制停止 (PID=${pid})"
    return 0
  fi

  # 清理失效 PID 文件
  if [[ -f "${PID_FILE}" ]]; then
    rm -f "${PID_FILE}"
  fi

  # 兜底检查残留 run.py 进程
  local orphans
  orphans="$(find_orphan_pids)"
  if [[ -n "${orphans}" ]]; then
    log_warn "未找到有效 PID 文件，但发现项目残留进程: ${orphans//$'\n'/ }，正在停止..."
    for opid in ${orphans}; do
      kill -TERM "${opid}" 2>/dev/null || true
    done
    sleep 1
    log_ok "已发送停止信号给残留进程"
  else
    log_info "${APP_NAME} 当前未在运行"
  fi
}

cmd_restart() {
  cmd_stop
  sleep 0.5
  cmd_start
}

cmd_deploy() {
  local branch="${1:-${GIT_BRANCH}}"
  log_info "========== 开始一键部署 ${APP_NAME} =========="
  cmd_pull "${branch}"
  if [[ "${INSTALL_DEPS}" == "1" || -d "${APP_DIR}/.venv" || -d "${APP_DIR}/venv" ]]; then
    install_dependencies
  else
    log_info "跳过 pip 安装（如需自动安装依赖请设置 INSTALL_DEPS=1 ./desploy.sh deploy）"
  fi
  cmd_restart
  log_ok "========== ${APP_NAME} 部署完成 =========="
}

cmd_status() {
  local host port pid
  host="$(get_app_host)"
  port="$(get_app_port)"

  if pid="$(get_running_pid)"; then
    local uptime_info
    uptime_info="$(ps -o etime= -p "${pid}" 2>/dev/null | tr -d '[:space:]' || echo 'unknown')"
    log_ok "${APP_NAME} 正在运行"
    echo "  PID      : ${pid}"
    echo "  运行时长 : ${uptime_info}"
    echo "  监听地址 : http://${host}:${port}/"
    echo "  配置文件 : ${ENV_FILE}"
    echo "  日志文件 : ${LOG_FILE}"
    if health_check; then
      echo "  健康检查 : OK (/api/config 正常响应)"
    else
      echo "  健康检查 : WARN (进程存活但 HTTP 探活失败)"
    fi
  else
    log_warn "${APP_NAME} 未运行"
    echo "  配置地址 : http://${host}:${port}/"
    echo "  日志文件 : ${LOG_FILE}"
    return 1
  fi
}

cmd_logs() {
  local lines="${1:-}"
  if [[ ! -f "${LOG_FILE}" ]]; then
    log_warn "日志文件尚不存在: ${LOG_FILE}"
    exit 0
  fi
  if [[ -n "${lines}" ]]; then
    tail -n "${lines}" "${LOG_FILE}"
  else
    log_info "正在实时查看日志 (${LOG_FILE})，按 Ctrl+C 退出..."
    tail -n 60 -f "${LOG_FILE}"
  fi
}

cmd_help() {
  cat <<EOF
Site Spider 部署与管理脚本 (desploy.sh)

用法:
  ./desploy.sh <命令> [参数]

命令列表:
  start              后台启动 Site Spider Web 服务（读取 .env 配置）
  stop               优雅停止正在运行的服务
  restart            重启服务（stop + start）
  status             查看运行状态、PID、时长与 HTTP 健康检查
  pull [branch]      拉取最新 Git 代码（默认当前分支）
  deploy [branch]    一键发布：拉取代码 -> 可选更新依赖 -> 重启服务
  logs [lines]       查看服务日志（不指定行数时持续 tail -f 滚动输出）
  help               显示本帮助信息

示例:
  ./desploy.sh start
  ./desploy.sh status
  ./desploy.sh restart
  ./desploy.sh pull main
  INSTALL_DEPS=1 ./desploy.sh deploy main
  PYTHON_BIN=/usr/bin/python3 ./desploy.sh start
EOF
}

# ---------------- 主入口 ----------------
main() {
  local action="${1:-help}"
  shift || true

  case "${action}" in
    start)   cmd_start "$@" ;;
    stop)    cmd_stop "$@" ;;
    restart) cmd_restart "$@" ;;
    status)  cmd_status "$@" ;;
    pull)    cmd_pull "$@" ;;
    deploy)  cmd_deploy "$@" ;;
    logs)    cmd_logs "$@" ;;
    help|-h|--help) cmd_help ;;
    *)
      log_err "未知命令: ${action}"
      echo ""
      cmd_help
      exit 1
      ;;
  esac
}

main "$@"
