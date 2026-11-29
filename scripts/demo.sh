#!/usr/bin/env bash
# 演示脚本：已播片段再次办单（复用占额）+ 两类占额（实播永久 / 待播可释放）。
#
# 用法：先启动服务（docker compose up --build 或本地 uvicorn），再执行 ./scripts/demo.sh
#   BASE_URL=http://localhost:8000 ./scripts/demo.sh
set -euo pipefail

BASE="${BASE_URL:-http://localhost:8000}"

pretty() { python3 -m json.tool; }
step() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }
jid() { python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])'; }

post() { curl -s -X POST "$BASE$1" -H 'Content-Type: application/json' -d "${2:-}"; }
get() { curl -s "$BASE$1"; }

step "0. 示例访谈（启动时自动播种）：时长 3,600,000ms，同意公开 600,000ms"
get /interviews/1 | pretty

step "1. 摘播单 A：[0,300000) + [600000,660000)，占额 360,000ms"
A_JSON=$(post /orders '{
  "interview_id": 1,
  "segments": [
    {"start_ms": 0, "end_ms": 300000},
    {"start_ms": 600000, "end_ms": 660000}
  ]
}')
echo "$A_JSON" | pretty
A=$(echo "$A_JSON" | jid)

step "2. 摘播单 B：[240000,540000)，与 A 重叠 [240000,300000) 只占一份"
B_JSON=$(post /orders '{
  "interview_id": 1,
  "segments": [{"start_ms": 240000, "end_ms": 540000}]
}')
echo "$B_JSON" | pretty
B=$(echo "$B_JSON" | jid)

step "3. 超额演示：再申请 [540000,541000)，超出 1000ms，整单退回并报差"
post /orders '{
  "interview_id": 1,
  "segments": [{"start_ms": 540000, "end_ms": 541000}]
}' | pretty

step "4. 结单 A：实播 [10000,70000)（60s），未播部分释放；另一段待播 B 仍覆盖的保留"
post "/orders/$A/settlement" '{
  "segments": [{"start_ms": 10000, "end_ms": 70000}]
}' | pretty
printf 'A 结单后：'; get "/orders/$A" | python3 -c 'import json,sys; d=json.load(sys.stdin)["interview"]; print({k:d[k] for k in ("used_ms","pending_ms","settled_ms","remaining_ms")})'

step "5. 已播片段再次办单 C：[20000,50000) 完全落在 A 的实播 [10000,70000) 内"
C_JSON=$(post /orders '{
  "interview_id": 1,
  "segments": [{"start_ms": 20000, "end_ms": 50000}]
}')
echo "$C_JSON" | pretty
C=$(echo "$C_JSON" | jid)
printf 'C 受理后：'; get "/orders/$C" | python3 -c 'import json,sys; d=json.load(sys.stdin)["interview"]; print({k:d[k] for k in ("used_ms","pending_ms","settled_ms","remaining_ms")})'
echo "（占额未增加：已实播片段永久占额，复播只落单据）"

step "6. 结单 C：实播片段早已播过，占额记录不写"
post "/orders/$C/settlement" '{
  "segments": [{"start_ms": 20000, "end_ms": 50000}]
}' | pretty
printf 'C 结单后：'; get "/orders/$C" | python3 -c 'import json,sys; d=json.load(sys.stdin)["interview"]; print({k:d[k] for k in ("used_ms","pending_ms","settled_ms","remaining_ms")})'

step "7. 撤单 B：只释放仍未播且已无待播单覆盖的部分"
post "/orders/$B/cancellation" | pretty
printf '撤单 B 后：'; get /interviews/1 | python3 -c 'import json,sys; d=json.load(sys.stdin); print({k:d[k] for k in ("used_ms","pending_ms","settled_ms","remaining_ms")})'

step "8. 撤单后拒收播出回报（409）"
post "/orders/$B/settlement" '{"segments": []}' | pretty

step "9. 结单后也拒收重复回报（409）"
post "/orders/$A/settlement" '{"segments": []}' | pretty

step "10. 查单：C 状态与访谈剩余额度"
get "/orders/$C" | pretty
