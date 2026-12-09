#!/usr/bin/env bash
# ==============================================================================
# Site Spider 部署与启停管理脚本 (macOS / Linux 通用，支持宿主机进程与 Docker)
#
# 宿主机进程模式用法:
#   ./desploy.sh start                    启动服务（后台运行）
#   ./desploy.sh stop                     停止服务
#   ./desploy.sh restart                  重启服务
#   ./desploy.sh status                   查看运行状态与健康检查
#   ./desploy.sh pull [branch]            拉取最新 Git 代码
#   ./desploy.sh deploy [branch]          一键发布（拉取代码 + 更新依赖 + 重启服务）
#   ./desploy.sh logs [n]                 查看日志（不传 n 则 tail -f 实时跟踪）
#
# Docker 容器模式用法（推荐线上部署）:
#   ./desploy.sh docker start [--no-build]            构建镜像并后台启动容器
#   ./desploy.sh docker restart [--no-build|--no-cache] 重建镜像并重启容器（更新部署）
#   ./desploy.sh docker deploy [branch] [--no-cache]  一键线上更新（Git 拉取 + 重建重启）
#   ./desploy.sh docker stop                          停止容器
#   ./desploy.sh docker down                          停止并移除容器（保留 output 数据）
#   ./desploy.sh docker build [--no-cache]            单独构建镜像
#   ./desploy.sh docker status                        查看容器状态与健康检查
#   ./desploy.sh docker logs [n]                      查看容器日志（不传 n 则实时跟踪）
#   ./desploy.sh docker help                          显示 Docker 模式帮助
#
#   ./desploy.sh help                     显示帮助信息
#
# 可选环境变量覆盖:
#   PYTHON_BIN=/usr/bin/python3           指定 Python 解释器（宿主机模式）
#   GIT_REMOTE=origin                     指定 Git 远程名
#   GIT_BRANCH=main                       指定默认拉取分支
#   INSTALL_DEPS=1                        宿主机 deploy 时自动 pip install -r requirements.txt
#   INSTALL_PLAYWRIGHT=false              Docker 构建时跳过 Playwright/Chromium（轻量镜像）
# ==============================================================================

set -euo pipefail

resolve_script_dir() {
  local src="${BASH_SOURCE[0]}"
  while [[ -L "${src}" ]]; do
    local dir
    dir="$(cd -P "$(dirname "${src}")" && pwd)"
    src="$(readlink "${src}")"
    [[ "${src}" != /* ]] && src="${dir}/${src}"
  done
  cd -P "$(dirname "${src}")" && pwd
}

APP_NAME="site_spider"
APP_DIR="$(resolve_script_dir)"
ENV_FILE="${APP_DIR}/.env"
ENV_EXAMPLE="${APP_DIR}/.env.example"
RUN_SCRIPT="${APP_DIR}/run.py"
REQ_FILE="${APP_DIR}/requirements.txt"
COMPOSE_FILE="${APP_DIR}/docker-compose.yml"
DOCKER_SERVICE="${DOCKER_SERVICE:-site_spider}"
DOCKER_COMPOSE_CMD=()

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

get_app_host() {
  if [[ -n "${APP_HOST:-}" ]]; then
    printf '%s' "${APP_HOST}"
  else
    read_env_val "APP_HOST" "127.0.0.1"
  fi
}

get_app_port() {
  if [[ -n "${APP_PORT:-}" ]]; then
    printf '%s' "${APP_PORT}"
  else
    read_env_val "APP_PORT" "8765"
  fi
}

get_docker_bind_host() {
  if [[ -n "${DOCKER_BIND_HOST:-}" ]]; then
    printf '%s' "${DOCKER_BIND_HOST}"
  else
    read_env_val "DOCKER_BIND_HOST" "0.0.0.0"
  fi
}

get_docker_container_name() {
  if [[ -n "${DOCKER_CONTAINER_NAME:-}" ]]; then
    printf '%s' "${DOCKER_CONTAINER_NAME}"
  else
    read_env_val "DOCKER_CONTAINER_NAME" "site-spider"
  fi
}

get_output_dir() {
  if [[ -n "${OUTPUT_DIR:-}" ]]; then
    printf '%s' "${OUTPUT_DIR}"
  else
    read_env_val "OUTPUT_DIR" "./output"
  fi
}

normalize_docker_output_dir() {
  local raw
  raw="$(get_output_dir)"
  if [[ -z "${raw}" ]]; then
    printf './output'
  elif [[ "${raw}" == /* || "${raw}" == ./* || "${raw}" == ../* ]]; then
    printf '%s' "${raw}"
  else
    printf './%s' "${raw}"
  fi
}

ensure_output_dir() {
  local dir
  dir="$(normalize_docker_output_dir)"
  if [[ "${dir}" == /* ]]; then
    mkdir -p "${dir}"
  else
    mkdir -p "${APP_DIR}/${dir#./}"
  fi
}

to_probe_host() {
  local host="$1"
  if [[ "${host}" == "0.0.0.0" || "${host}" == "::" || -z "${host}" ]]; then
    printf '127.0.0.1'
  else
    printf '%s' "${host}"
  fi
}

get_probe_host() {
  to_probe_host "$(get_app_host)"
}

get_docker_probe_host() {
  to_probe_host "$(get_docker_bind_host)"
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

http_probe() {
  local url="$1"
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --noproxy '*' --max-time 2 "${url}" >/dev/null 2>&1
    return $?
  fi
  if command -v wget >/dev/null 2>&1; then
    wget -q --no-proxy --timeout=2 -O /dev/null "${url}" >/dev/null 2>&1
    return $?
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c "import urllib.request; op = urllib.request.build_opener(urllib.request.ProxyHandler({})); r = op.open('${url}', timeout=2); code = r.status; r.close(); raise SystemExit(0 if code == 200 else 1)" >/dev/null 2>&1
    return $?
  fi
  return 2
}

health_check() {
  local probe_host port url rc=0
  probe_host="$(get_probe_host)"
  port="$(get_app_port)"
  url="http://${probe_host}:${port}/api/config"

  http_probe "${url}" && return 0 || rc=$?
  if (( rc == 2 )); then
    local py
    py="$(detect_python)"
    "${py}" -c "import urllib.request; op = urllib.request.build_opener(urllib.request.ProxyHandler({})); r = op.open('${url}', timeout=2); code = r.status; r.close(); raise SystemExit(0 if code == 200 else 1)" >/dev/null 2>&1
    return $?
  fi
  return "${rc}"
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

# ---------------- Docker 部署管理 ----------------
detect_docker_compose() {
  if ! command -v docker >/dev/null 2>&1; then
    log_err "未检测到 docker 命令，请先安装 Docker: https://docs.docker.com/engine/install/"
    exit 1
  fi

  if [[ ! -f "${COMPOSE_FILE}" ]]; then
    log_err "未找到 Docker Compose 配置文件: ${COMPOSE_FILE}"
    exit 1
  fi

  if docker compose version >/dev/null 2>&1; then
    DOCKER_COMPOSE_CMD=(docker compose)
  elif command -v docker-compose >/dev/null 2>&1; then
    DOCKER_COMPOSE_CMD=(docker-compose)
  else
    log_err "未检测到 docker compose 或 docker-compose，请先安装 Docker Compose 插件"
    exit 1
  fi

  if ! docker info >/dev/null 2>&1; then
    log_err "无法连接 Docker 守护进程，请确认 Docker 服务已启动，或当前用户具备 docker 权限（必要时使用 sudo）"
    exit 1
  fi
}

run_docker_compose() {
  local compose_output_dir
  compose_output_dir="$(normalize_docker_output_dir)"
  (
    cd "${APP_DIR}"
    OUTPUT_DIR="${compose_output_dir}" "${DOCKER_COMPOSE_CMD[@]}" -f "${COMPOSE_FILE}" "$@"
  )
}

get_docker_container_id() {
  local cid
  cid="$(run_docker_compose ps -a -q "${DOCKER_SERVICE}" 2>/dev/null | head -n 1 || true)"
  if [[ -z "${cid}" ]]; then
    cid="$(docker ps -a --filter "name=^/$(get_docker_container_name)$" -q 2>/dev/null | head -n 1 || true)"
  fi
  printf '%s' "${cid}"
}

docker_health_check() {
  local probe_host port url rc=0
  probe_host="$(get_docker_probe_host)"
  port="$(get_app_port)"
  url="http://${probe_host}:${port}/api/config"

  http_probe "${url}" && return 0 || rc=$?
  if (( rc == 2 )); then
    local cid
    cid="$(get_docker_container_id)"
    if [[ -n "${cid}" ]]; then
      docker exec "${cid}" python -c "import urllib.request; op = urllib.request.build_opener(urllib.request.ProxyHandler({})); r = op.open('http://127.0.0.1:8765/api/config', timeout=2); code = r.status; r.close(); raise SystemExit(0 if code == 200 else 1)" >/dev/null 2>&1
      return $?
    fi
  fi
  return "${rc}"
}

wait_docker_healthy() {
  local action_label="${1:-启动}"
  local bind_host port output_dir cid running i=0
  bind_host="$(get_docker_bind_host)"
  port="$(get_app_port)"
  output_dir="$(normalize_docker_output_dir)"

  while (( i < 40 )); do
    cid="$(get_docker_container_id)"
    if [[ -n "${cid}" ]]; then
      running="$(docker inspect -f '{{.State.Running}}' "${cid}" 2>/dev/null || echo false)"
      if [[ "${running}" != "true" ]]; then
        log_err "${APP_NAME} Docker 容器${action_label}失败，容器已退出。最近日志如下："
        run_docker_compose logs --tail=40 "${DOCKER_SERVICE}" || true
        exit 1
      fi
    fi

    if docker_health_check; then
      log_ok "${APP_NAME} Docker 服务${action_label}成功！"
      log_ok "访问地址: http://${bind_host}:${port}/"
      log_info "容器名称: $(get_docker_container_name)"
      log_info "数据目录: ${output_dir} -> /app/output"
      return 0
    fi

    sleep 0.5
    (( i += 1 ))
  done

  cid="$(get_docker_container_id)"
  running="$(docker inspect -f '{{.State.Running}}' "${cid}" 2>/dev/null || echo false)"
  if [[ -n "${cid}" && "${running}" == "true" ]]; then
    log_warn "${APP_NAME} Docker 容器已运行，但 HTTP 健康检查暂未响应，请执行 ./desploy.sh docker logs 查看日志"
    return 0
  fi

  log_err "${APP_NAME} Docker 服务${action_label}超时失败"
  run_docker_compose logs --tail=40 "${DOCKER_SERVICE}" || true
  exit 1
}

cmd_docker_build() {
  detect_docker_compose
  ensure_env_file

  log_info "正在构建 ${APP_NAME} Docker 镜像 (${COMPOSE_FILE}) ..."
  if (( $# > 0 )); then
    run_docker_compose build "$@" "${DOCKER_SERVICE}"
  else
    run_docker_compose build "${DOCKER_SERVICE}"
  fi
  log_ok "${APP_NAME} Docker 镜像构建完成"
}

cmd_docker_start() {
  local no_build=0 no_cache=0 force_recreate=0
  while (( $# > 0 )); do
    case "$1" in
      --no-build)       no_build=1 ;;
      --no-cache)       no_cache=1 ;;
      --force-recreate) force_recreate=1 ;;
      *)
        log_err "docker start 不支持的参数: $1"
        cmd_docker_help
        exit 1
        ;;
    esac
    shift
  done

  detect_docker_compose
  ensure_env_file
  ensure_output_dir

  local host_pid
  if host_pid="$(get_running_pid)"; then
    log_warn "检测到宿主机进程模式 ${APP_NAME} 正在运行 (PID=${host_pid})，若端口 $(get_app_port) 冲突请先执行 ./desploy.sh stop"
  fi

  log_info "正在启动 ${APP_NAME} Docker 服务 ..."
  log_info "配置文件: ${COMPOSE_FILE}"
  log_info "监听映射: $(get_docker_bind_host):$(get_app_port) -> container:8765"
  log_info "输出挂载: $(normalize_docker_output_dir) -> /app/output"

  local up_args=(up -d)
  if (( force_recreate == 1 )); then
    up_args+=(--force-recreate)
  fi

  if (( no_cache == 1 )); then
    run_docker_compose build --no-cache "${DOCKER_SERVICE}"
    run_docker_compose "${up_args[@]}" "${DOCKER_SERVICE}"
  elif (( no_build == 1 )); then
    up_args+=(--no-build)
    run_docker_compose "${up_args[@]}" "${DOCKER_SERVICE}"
  else
    up_args+=(--build)
    run_docker_compose "${up_args[@]}" "${DOCKER_SERVICE}"
  fi

  wait_docker_healthy "启动"
}

cmd_docker_restart() {
  local no_build=0 no_cache=0 do_pull=0 pull_branch=""
  while (( $# > 0 )); do
    case "$1" in
      --no-build) no_build=1 ;;
      --no-cache) no_cache=1 ;;
      --pull)
        do_pull=1
        if (( $# > 1 )) && [[ "$2" != --* ]]; then
          pull_branch="$2"
          shift
        fi
        ;;
      *)
        log_err "docker restart 不支持的参数: $1"
        cmd_docker_help
        exit 1
        ;;
    esac
    shift
  done

  detect_docker_compose
  ensure_env_file
  ensure_output_dir

  if (( do_pull == 1 )); then
    cmd_pull "${pull_branch}"
  fi

  if (( no_build == 1 )); then
    log_info "正在跳过构建并重建重启 ${APP_NAME} Docker 容器（将重新加载 .env 配置）..."
    run_docker_compose up -d --no-build --force-recreate "${DOCKER_SERVICE}"
  elif (( no_cache == 1 )); then
    log_info "正在无缓存重新构建并重启 ${APP_NAME} Docker 容器 ..."
    run_docker_compose build --no-cache "${DOCKER_SERVICE}"
    run_docker_compose up -d --force-recreate "${DOCKER_SERVICE}"
  else
    log_info "正在重建最新镜像并更新重启 ${APP_NAME} Docker 容器 ..."
    run_docker_compose up -d --build --force-recreate "${DOCKER_SERVICE}"
  fi

  wait_docker_healthy "重启/更新"
}

cmd_docker_deploy() {
  local branch="${GIT_BRANCH}" no_cache=0
  while (( $# > 0 )); do
    case "$1" in
      --no-cache) no_cache=1 ;;
      --*)
        log_err "docker deploy 不支持的参数: $1"
        cmd_docker_help
        exit 1
        ;;
      *)
        branch="$1"
        ;;
    esac
    shift
  done

  detect_docker_compose
  ensure_env_file
  ensure_output_dir

  log_info "========== 开始 Docker 一键线上部署 ${APP_NAME} =========="
  cmd_pull "${branch}"
  if (( no_cache == 1 )); then
    cmd_docker_restart --no-cache
  else
    cmd_docker_restart
  fi
  log_ok "========== ${APP_NAME} Docker 部署完成 =========="
}

cmd_docker_stop() {
  detect_docker_compose
  ensure_env_file

  log_info "正在停止 ${APP_NAME} Docker 容器 ..."
  run_docker_compose stop "${DOCKER_SERVICE}"
  log_ok "${APP_NAME} Docker 容器已停止"
}

cmd_docker_down() {
  detect_docker_compose
  ensure_env_file

  log_info "正在停止并移除 ${APP_NAME} Docker 容器与网络 ..."
  run_docker_compose down
  log_ok "${APP_NAME} Docker 容器已移除（宿主机数据目录 $(normalize_docker_output_dir) 已保留）"
}

cmd_docker_status() {
  detect_docker_compose
  ensure_env_file

  local bind_host port output_dir cid
  bind_host="$(get_docker_bind_host)"
  port="$(get_app_port)"
  output_dir="$(normalize_docker_output_dir)"
  cid="$(get_docker_container_id)"

  if [[ -z "${cid}" ]]; then
    log_warn "${APP_NAME} Docker 容器尚未创建"
    echo "  配置文件 : ${COMPOSE_FILE}"
    echo "  配置地址 : http://${bind_host}:${port}/"
    echo "  数据目录 : ${output_dir} -> /app/output"
    return 1
  fi

  local state_status running health_status image_name started_at cname
  state_status="$(docker inspect -f '{{.State.Status}}' "${cid}" 2>/dev/null || echo 'unknown')"
  running="$(docker inspect -f '{{.State.Running}}' "${cid}" 2>/dev/null || echo 'false')"
  health_status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "${cid}" 2>/dev/null || echo 'unknown')"
  image_name="$(docker inspect -f '{{.Config.Image}}' "${cid}" 2>/dev/null || echo 'unknown')"
  started_at="$(docker inspect -f '{{.State.StartedAt}}' "${cid}" 2>/dev/null || echo 'unknown')"
  cname="$(docker inspect -f '{{.Name}}' "${cid}" 2>/dev/null | sed 's#^/##' || get_docker_container_name)"

  if [[ "${running}" == "true" ]]; then
    log_ok "${APP_NAME} Docker 容器正在运行"
    echo "  容器名称 : ${cname}"
    echo "  容器 ID  : ${cid:0:12}"
    echo "  镜像     : ${image_name}"
    echo "  运行状态 : ${state_status} (docker health: ${health_status})"
    echo "  启动时间 : ${started_at}"
    echo "  监听地址 : http://${bind_host}:${port}/"
    echo "  数据目录 : ${output_dir} -> /app/output"
    if docker_health_check; then
      echo "  健康检查 : OK (/api/config 正常响应)"
    else
      echo "  健康检查 : WARN (容器运行中但 HTTP 探活失败)"
    fi
    return 0
  else
    log_warn "${APP_NAME} Docker 容器未运行"
    echo "  容器名称 : ${cname}"
    echo "  容器 ID  : ${cid:0:12}"
    echo "  当前状态 : ${state_status}"
    echo "  配置地址 : http://${bind_host}:${port}/"
    echo "  数据目录 : ${output_dir} -> /app/output"
    return 1
  fi
}

cmd_docker_logs() {
  detect_docker_compose
  ensure_env_file

  local lines="${1:-}"
  if [[ -n "${lines}" ]]; then
    run_docker_compose logs --tail="${lines}" "${DOCKER_SERVICE}"
  else
    log_info "正在实时查看 Docker 容器日志 (${DOCKER_SERVICE})，按 Ctrl+C 退出..."
    run_docker_compose logs --tail=60 -f "${DOCKER_SERVICE}"
  fi
}

cmd_docker_help() {
  cat <<EOF
Site Spider Docker 部署与管理命令 (desploy.sh docker)

用法:
  ./desploy.sh docker <子命令> [参数]

子命令列表:
  start [--no-build|--no-cache]            构建镜像并后台启动容器（自动初始化 .env）
  restart [--no-build|--no-cache] [--pull] 重建最新镜像并强制重启容器（线上代码/.env 更新生效）
  deploy [branch] [--no-cache]             一键线上发布：Git 拉取最新代码 -> 重建镜像 -> 重启容器
  update [branch] [--no-cache]             deploy 的别名
  stop                                     停止容器
  down                                     停止并移除容器与网络（保留 output/ 持久化数据）
  build [--no-cache]                       单独构建 Docker 镜像
  status | ps                              查看容器状态、端口映射与 HTTP 健康检查
  logs [lines]                             查看容器日志（不传行数则实时 -f 跟踪）
  help                                     显示本帮助信息

示例:
  ./desploy.sh docker start
  ./desploy.sh docker restart
  ./desploy.sh docker restart --no-build
  ./desploy.sh docker deploy main
  ./desploy.sh docker status
  ./desploy.sh docker logs 100
  INSTALL_PLAYWRIGHT=false ./desploy.sh docker start
EOF
}

cmd_docker() {
  local sub="${1:-help}"
  shift || true

  case "${sub}" in
    start)            cmd_docker_start "$@" ;;
    restart)          cmd_docker_restart "$@" ;;
    stop)             cmd_docker_stop "$@" ;;
    down)             cmd_docker_down "$@" ;;
    build)            cmd_docker_build "$@" ;;
    deploy|update)    cmd_docker_deploy "$@" ;;
    status|ps)        cmd_docker_status "$@" ;;
    logs)             cmd_docker_logs "$@" ;;
    help|-h|--help)   cmd_docker_help ;;
    *)
      log_err "未知 Docker 子命令: ${sub}"
      echo ""
      cmd_docker_help
      exit 1
      ;;
  esac
}

cmd_help() {
  cat <<EOF
Site Spider 部署与管理脚本 (desploy.sh)

用法:
  ./desploy.sh <命令> [参数]
  ./desploy.sh docker <子命令> [参数]

宿主机进程命令:
  start              后台启动 Site Spider Web 服务（读取 .env 配置）
  stop               优雅停止正在运行的服务
  restart            重启服务（stop + start）
  status             查看运行状态、PID、时长与 HTTP 健康检查
  pull [branch]      拉取最新 Git 代码（默认当前分支）
  deploy [branch]    一键发布：拉取代码 -> 可选更新依赖 -> 重启服务
  logs [lines]       查看服务日志（不指定行数时持续 tail -f 滚动输出）

Docker 容器命令（线上部署推荐）:
  docker start       构建镜像并后台启动容器（自动初始化 .env 与 output/）
  docker restart     重建镜像并重启容器（代码或 .env 更新后部署生效）
  docker deploy [br] 一键线上更新：拉取 Git 代码 -> 重建镜像 -> 重启容器
  docker stop        停止容器
  docker down        停止并移除容器（保留 output/ 抓取数据）
  docker build       单独构建 Docker 镜像（支持 --no-cache）
  docker status      查看容器状态与 HTTP 健康检查
  docker logs [n]    查看容器日志（不传 n 则实时跟踪）
  docker help        查看 Docker 详细用法与参数说明

  help               显示本帮助信息

示例:
  ./desploy.sh start
  ./desploy.sh docker start
  ./desploy.sh docker restart
  ./desploy.sh docker deploy main
  ./desploy.sh docker status
  INSTALL_DEPS=1 ./desploy.sh deploy main
  INSTALL_PLAYWRIGHT=false ./desploy.sh docker start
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
    docker)  cmd_docker "$@" ;;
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
