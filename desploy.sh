#!/usr/bin/env bash
# 兼容旧入口：所有命令转发至规范命名的 deploy.sh
set -euo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "[WARN] desploy.sh 已重命名为 deploy.sh，本次自动为您转发执行..." >&2
exec "${SCRIPT_DIR}/deploy.sh" "$@"
