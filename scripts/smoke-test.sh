#!/usr/bin/env sh
set -eu
# 部署后冒烟测试：从集群内访问 Service（CI 部署阶段也可传 BASE_URL）
BASE_URL="${BASE_URL:-http://xiaoan-stream.xiaoan-stream.svc.cluster.local:8765}"
python tests/smoke_test.py --base "$BASE_URL" --quick
