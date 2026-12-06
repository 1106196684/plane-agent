#!/bin/sh
# plane-agent M3：提交前跑程序硬卡的轻量子集（AST / 版本 / 油猴双副本 / 外发边界 / 凭据）。
# 不跑单测/评测/prompt，避免拖慢提交；全量门禁由 check_all.py 与 CI 负责。
# 这条 hook 是本地文件（.git/hooks 不入库），团队clone后需手动安装，故同步一份到 scripts/。
set -e
PY="${PYTHON:-python3}"
exec "$PY" scripts/check_all.py \
  --only ast --only version --only userscript --only egress --only secret
