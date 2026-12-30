#!/usr/bin/env sh
set -eu
# 部署后快速冒烟：在业务容器内执行，避免依赖 Runner 宿主机的 Python 环境
NAMESPACE="${SMOKE_NAMESPACE:-xiaoan-stream}"
DEPLOYMENT="${SMOKE_DEPLOYMENT:-xiaoan-stream}"
kubectl -n "${NAMESPACE}" exec "deployment/${DEPLOYMENT}" -- \
  python tests/smoke_test.py --base http://127.0.0.1:8765 --quick
