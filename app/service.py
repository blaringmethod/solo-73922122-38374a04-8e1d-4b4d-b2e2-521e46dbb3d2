"""摘播单业务逻辑。

所有写操作在 BEGIN IMMEDIATE 事务内完成：
1. 读 interviews 聚合行（含 used_ms / settled_ms / pending_ms），不逐张读取已结单；
2. 通过 coverage 覆盖表的 pending_count / settled_count 维护两类占额：
   - 待播计数只记在尚未实播的区间；
   - 实播一旦出现即永久占额，并清掉该段此前的待播计数；
3. 只重写与本次区间相交的覆盖行；若重算结果与现有覆盖行完全一致（纯复播，
   或原批准范围已全部播过的单据结单 / 撤单），则跳过写入，额度行也不动；
4. 事务内复查 used_ms <= quota_ms，超额即整体 ROLLBACK，实现整单退回。
"""

from __future__ import annotations

import sqlite3
from typing import Iterable, Sequence

from .errors import (
    EmptySegments,
    InterviewNotFound,
    OrderNotFound,
    OrderNotPending,
    QuotaExceeded,
    ReportOutOfApprovedRange,
    SegmentOutOfRange,
)
from .intervals import covered_by, normalize_segments

Segment = tuple[int, int]  # 左闭右开 [start_ms, end_ms)
CoverageRow = tuple[int, int, int, int]  # start, end, pending_count, settled_count


# ---------------------------------------------------------------- 覆盖表

def _read_rows(conn: sqlite3.Connection, interview_id: int, lo: int, hi: int) -> list[CoverageRow]:
    """只读取与本次区间相交（含相邻）的覆盖行，不扫描历史单据。"""
    return [
        (r["start_ms"], r["end_ms"], r["pending_count"], r["settled_count"])
        for r in conn.execute(
            "SELECT start_ms, end_ms, pending_count, settled_count FROM coverage "
            "WHERE interview_id = ? AND start_ms <= ? AND end_ms >= ? ORDER BY start_ms",
            (interview_id, hi, lo),
        )
    ]


def _applyOps(
    rows: Sequence[CoverageRow],
    ops: Sequence[tuple[Sequence[Segment], int, int]],
) -> tuple[list[CoverageRow], int, int, int]:
    """在受影响范围内重算覆盖行。

    rows: 现有覆盖行 (start, end, pending, settled)；
    ops:  [(segments, pending_delta, settled_delta), ...]
    规则：
    - settled_delta > 0：该段标记为已实播（settled 置 1），并清除待播计数；
    - settled_delta = 0：待播计数按 pending_delta 增减，最低为 0；
      已经实播的段不再记待播计数（不再写占额记录）。
    返回 (新覆盖行, used 变化量, pending 变化量, settled 变化量)。
    """
    points: set[int] = set()
    for s, e, _, _ in rows:
        points.add(s)
        points.add(e)
    for segments, _, _ in ops:
        for s, e in segments:
            points.add(s)
            points.add(e)
    pts = sorted(points)

    def find(a: int) -> tuple[int, int]:
        for s, e, pending, settled in rows:
            if s <= a < e:
                return pending, settled
        return 0, 0

    def deltas(a: int) -> tuple[int, int]:
        pend = settled = 0
        for segments, pend_delta, settled_delta in ops:
            if any(s <= a < e for s, e in segments):
                pend += pend_delta
                settled += settled_delta
        return pend, settled

    old_used = sum(e - s for s, e, _, _ in rows)
    old_pending = sum(e - s for s, e, p, st in rows if p > 0 and st == 0)
    old_settled = sum(e - s for s, e, p, st in rows if st > 0)
    new_used = new_pending = new_settled = 0

    new_rows: list[list[int]] = []
    for a, b in zip(pts, pts[1:]):
        if a >= b:
            continue
        base_pending, base_settled = find(a)
        pend_delta, settled_delta = deltas(a)
        if settled_delta > 0:
            pending, settled = 0, 1
        else:
            pending = max(0, base_pending + pend_delta)
            settled = base_settled
            if settled > 0:
                pending = 0
        if pending == 0 and settled == 0:
            continue
        new_used += b - a
        if settled > 0:
            new_settled += b - a
        else:
            new_pending += b - a
        if (
            new_rows
            and new_rows[-1][1] == a
            and new_rows[-1][2] == pending
            and new_rows[-1][3] == settled
        ):
            new_rows[-1][1] = b
        else:
            new_rows.append([a, b, pending, settled])
    return (
        [(s, e, p, st) for s, e, p, st in new_rows],
        new_used - old_used,
        new_pending - old_pending,
        new_settled - old_settled,
    )


def _write_coverage(
    conn: sqlite3.Connection,
    interview_id: int,
    rows: Sequence[CoverageRow],
    ops: Sequence[tuple[Sequence[Segment], int, int]],
) -> tuple[int, int, int]:
    """重写受影响覆盖行并同步聚合列，返回 (used, pending, settled) 变化量。

    若重算结果与现有覆盖行完全一致（纯复播、批准范围已全部播过的结单 / 撤单），
    则一次写入都不做，聚合列也不动。
    """
    segments = [seg for op_segments, _, _ in ops for seg in op_segments]
    if not segments:
        return (0, 0, 0)
    lo = min(s for s, _ in segments)
    hi = max(e for _, e in segments)
    new_rows, used_delta, pending_delta, settled_delta = _applyOps(rows, ops)
    if new_rows == list(rows):
        return (0, 0, 0)
    conn.execute(
        "DELETE FROM coverage WHERE interview_id = ? AND start_ms <= ? AND end_ms >= ?",
        (interview_id, hi, lo),
    )
    conn.executemany(
        "INSERT INTO coverage "
        "(interview_id, start_ms, end_ms, ref_count, pending_count, settled_count) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [(interview_id, s, e, p + st, p, st) for s, e, p, st in new_rows],
    )
    if used_delta or pending_delta or settled_delta:
        conn.execute(
            "UPDATE interviews SET used_ms = used_ms + ?, "
            "pending_ms = pending_ms + ?, settled_ms = settled_ms + ? WHERE id = ?",
            (used_delta, pending_delta, settled_delta, interview_id),
        )
    return (used_delta, pending_delta, settled_delta)


def adjust_coverage(
    conn: sqlite3.Connection,
    interview_id: int,
    segments: Sequence[Segment],
    delta: int,
) -> int:
    """调整待播占额（delta=+1 受理，-1 结单 / 撤单），返回 used_ms 变化量。

    只作用于尚未实播的段：已经实播的段不再有待播计数。
    """
    if not segments:
        return 0
    lo = min(s for s, _ in segments)
    hi = max(e for _, e in segments)
    rows = _read_rows(conn, interview_id, lo, hi)
    used_delta, _, _ = _write_coverage(conn, interview_id, rows, [(segments, delta, 0)])
    return used_delta


def settle_coverage(
    conn: sqlite3.Connection,
    interview_id: int,
    approved: Sequence[Segment],
    actual: Sequence[Segment],
) -> tuple[int, int, int]:
    """结单占额：批准区间待播计数 -1，实播区间永久占额。

    实播段一经出现即清掉待播计数；批准范围内已全部实播时不会有任何写入。
    """
    if not approved:
        return (0, 0, 0)
    lo = min(s for s, _ in approved)
    hi = max(e for _, e in approved)
    rows = _read_rows(conn, interview_id, lo, hi)
    ops = [(approved, -1, 0)]
    if actual:
        ops.append((actual, 0, +1))
    return _write_coverage(conn, interview_id, rows, ops)


# ---------------------------------------------------------------- 查询组装

def _interview_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "duration_ms": row["duration_ms"],
        "quota_ms": row["quota_ms"],
        "used_ms": row["used_ms"],
        "settled_ms": row["settled_ms"],
        "pending_ms": row["pending_ms"],
        "remaining_ms": row["quota_ms"] - row["used_ms"],
    }


def get_interview(conn: sqlite3.Connection, interview_id: int) -> dict:
    row = conn.execute("SELECT * FROM interviews WHERE id = ?", (interview_id,)).fetchone()
    if row is None:
        raise InterviewNotFound(f"访谈 {interview_id} 不存在", interview_id=interview_id)
    return _interview_dict(row)


def _fetch_order_row(conn: sqlite3.Connection, order_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise OrderNotFound(f"摘播单 {order_id} 不存在", order_id=order_id)
    return row


def _order_segments(conn: sqlite3.Connection, order_id: int, kind: str) -> list[Segment]:
    return [
        (r["start_ms"], r["end_ms"])
        for r in conn.execute(
            "SELECT start_ms, end_ms FROM order_segments "
            "WHERE order_id = ? AND kind = ? ORDER BY start_ms",
            (order_id, kind),
        )
    ]


def get_order(conn: sqlite3.Connection, order_id: int) -> dict:
    order = _fetch_order_row(conn, order_id)
    interview = get_interview(conn, order["interview_id"])
    seg = lambda kind: [  # noqa: E731
        {"start_ms": s, "end_ms": e} for s, e in _order_segments(conn, order_id, kind)
    ]
    return {
        "id": order["id"],
        "interview_id": order["interview_id"],
        "status": order["status"],
        "approved_segments": seg("APPROVED"),
        "actual_segments": seg("ACTUAL"),
        "created_at": order["created_at"],
        "settled_at": order["settled_at"],
        "cancelled_at": order["cancelled_at"],
        "interview": interview,
    }


# ---------------------------------------------------------------- 写操作

def _validate_within_duration(norm: Sequence[Segment], duration_ms: int) -> None:
    for s, e in norm:
        if s < 0 or e > duration_ms:
            raise SegmentOutOfRange(
                f"区间 [{s}, {e}) 超出原录音时长 [0, {duration_ms})",
                start_ms=s,
                end_ms=e,
                duration_ms=duration_ms,
            )


def create_interview(
    conn: sqlite3.Connection, name: str, duration_ms: int, quota_ms: int
) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO interviews (name, duration_ms, quota_ms) VALUES (?, ?, ?)",
            (name, duration_ms, quota_ms),
        )
        interview_id = cur.lastrowid
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_interview(conn, interview_id)


def create_order(
    conn: sqlite3.Connection, interview_id: int, segments: Iterable[Segment]
) -> dict:
    """受理摘播单。超额则整单退回（409）并报差多少毫秒。"""
    norm = normalize_segments(segments)
    if not norm:
        raise EmptySegments("至少需要一段左闭右开的毫秒区间")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM interviews WHERE id = ?", (interview_id,)
        ).fetchone()
        if row is None:
            raise InterviewNotFound(f"访谈 {interview_id} 不存在", interview_id=interview_id)
        _validate_within_duration(norm, row["duration_ms"])

        # 在写锁内插入单据：并发办单被串行化，orders.id 的分配顺序即生效先后。
        cur = conn.execute("INSERT INTO orders (interview_id) VALUES (?)", (interview_id,))
        order_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO order_segments (order_id, kind, start_ms, end_ms) "
            "VALUES (?, 'APPROVED', ?, ?)",
            [(order_id, s, e) for s, e in norm],
        )
        adjust_coverage(conn, interview_id, norm, +1)

        used_after = conn.execute(
            "SELECT used_ms FROM interviews WHERE id = ?", (interview_id,)
        ).fetchone()["used_ms"]
        if used_after > row["quota_ms"]:
            raise QuotaExceeded(
                "受理后占用将超出受访者同意公开的总额度，整单退回",
                excess_ms=used_after - row["quota_ms"],
                quota_ms=row["quota_ms"],
                used_ms=row["used_ms"],
                would_be_used_ms=used_after,
            )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_order(conn, order_id)


def settle_order(
    conn: sqlite3.Connection, order_id: int, segments: Iterable[Segment]
) -> dict:
    """编辑凭单号回报实际播出片段并结单。

    实播片段须落在原批准范围内；结单后实播永久占额，未播部分释放。
    segments 为空表示整单未播出，批准额度全部释放。
    """
    norm = normalize_segments(segments)
    conn.execute("BEGIN IMMEDIATE")
    try:
        order = _fetch_order_row(conn, order_id)
        if order["status"] != "PENDING":
            raise OrderNotPending(
                "单据已结单或已撤单，拒收播出回报",
                order_id=order_id,
                status=order["status"],
            )
        interview_id = order["interview_id"]
        duration_ms = conn.execute(
            "SELECT duration_ms FROM interviews WHERE id = ?", (interview_id,)
        ).fetchone()["duration_ms"]
        _validate_within_duration(norm, duration_ms)

        approved = _order_segments(conn, order_id, "APPROVED")
        if not covered_by(norm, approved):
            raise ReportOutOfApprovedRange(
                "回报的实播片段超出原批准范围",
                order_id=order_id,
                approved=[{"start_ms": s, "end_ms": e} for s, e in approved],
            )
        # 实播永久占额、清掉该段待播计数；批准范围里仍未播且已无待播单覆盖的部分释放。
        settle_coverage(conn, interview_id, approved, norm)
        conn.executemany(
            "INSERT INTO order_segments (order_id, kind, start_ms, end_ms) "
            "VALUES (?, 'ACTUAL', ?, ?)",
            [(order_id, s, e) for s, e in norm],
        )
        conn.execute(
            "UPDATE orders SET status = 'SETTLED', "
            "settled_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
            (order_id,),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_order(conn, order_id)


def cancel_order(conn: sqlite3.Connection, order_id: int) -> dict:
    """撤销未结单的单据，释放其仍未实播且无待播单覆盖的批准额度。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        order = _fetch_order_row(conn, order_id)
        if order["status"] != "PENDING":
            raise OrderNotPending(
                "仅待播单据可撤销",
                order_id=order_id,
                status=order["status"],
            )
        approved = _order_segments(conn, order_id, "APPROVED")
        adjust_coverage(conn, order["interview_id"], approved, -1)
        conn.execute(
            "UPDATE orders SET status = 'CANCELLED', "
            "cancelled_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
            (order_id,),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_order(conn, order_id)


# ---------------------------------------------------------------- 演示数据

def seed_demo(conn: sqlite3.Connection) -> None:
    """首次启动写入一条示例访谈，便于在 /docs 直接演示。"""
    if conn.execute("SELECT COUNT(*) AS n FROM interviews").fetchone()["n"] == 0:
        conn.execute(
            "INSERT INTO interviews (name, duration_ms, quota_ms) VALUES (?, ?, ?)",
            ("示例访谈：口述史第001期（时长60分钟，同意公开10分钟）", 3_600_000, 600_000),
        )
