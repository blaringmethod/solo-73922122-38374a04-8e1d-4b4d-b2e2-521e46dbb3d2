#!/usr/bin/env bash
# 演示脚本：两张重叠的摘播单 -> 先结一张 -> 再撤一张。
# 用法：先启动服务（docker compose up --build 或本地 uvicorn），再执行 ./scripts/demo.sh
set -euo pipefail

BASE="${BASE_URL:-http://localhost:8000}"

pretty() { python3 -m json.tool; }
step() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

step "0. 示例访谈（启动时自动播种）：时长 3,600,000ms，同意公开 600,000ms"
curl -s "$BASE/interviews/1" | pretty

step "1. 摘播单 #1：[0,300000) + [600000,660000)，占额 360,000ms"
curl -s -X POST "$BASE/orders" -H 'Content-Type: application/json' -d '{
  "interview_id": 1,
  "segments": [
    {"start_ms": 0, "end_ms": 300000},
    {"start_ms": 600000, "end_ms": 660000}
  ]
}' | pretty

step "2. 摘播单 #2：[240000,540000)，与 #1 重叠 [240000,300000) 只占一份"
curl -s -X POST "$BASE/orders" -H 'Content-Type: application/json' -d '{
  "interview_id": 1,
  "segments": [{"start_ms": 240000, "end_ms": 540000}]
}' | pretty

step "3. 超额演示：再申请 [540000,541000)，超出 1000ms，整单退回并报差"
curl -s -X POST "$BASE/orders" -H 'Content-Type: application/json' -d '{
  "interview_id": 1,
  "segments": [{"start_ms": 540000, "end_ms": 541000}]
}' | pretty

step "4. 结单 #1：实播 [10000,70000)（60s），未播部分释放"
curl -s -X POST "$BASE/orders/1/settlement" -H 'Content-Type: application/json' -d '{
  "segments": [{"start_ms": 10000, "end_ms": 70000}]
}' | pretty

step "5. 撤单 #2：释放其占额"
curl -s -X POST "$BASE/orders/2/cancellation" | pretty

step "6. 撤单后拒收播出回报（409）"
curl -s -X POST "$BASE/orders/2/settlement" -H 'Content-Type: application/json' -d '{
  "segments": [{"start_ms": 300000, "end_ms": 301000}]
}' | pretty

step "7. 结单后也拒收重复回报（409）"
curl -s -X POST "$BASE/orders/1/settlement" -H 'Content-Type: application/json' -d '{
  "segments": []
}' | pretty

step "8. 查单：#1 状态与访谈剩余额度"
curl -s "$BASE/orders/1" | pretty

step "9. 越界回报演示：新单 #3 批准 [0,1000)，回报 [0,2000) 被拒（422）"
curl -s -X POST "$BASE/orders" -H 'Content-Type: application/json' -d '{
  "interview_id": 1,
  "segments": [{"start_ms": 0, "end_ms": 1000}]
}' | pretty
curl -s -X POST "$BASE/orders/3/settlement" -H 'Content-Type: application/json' -d '{
  "segments": [{"start_ms": 0, "end_ms": 2000}]
}' | pretty
