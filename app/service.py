"""摘播单业务逻辑。

所有写操作在 BEGIN IMMEDIATE 事务内完成：
1. 读 interviews 聚合行（含 used_ms），不逐张读取已结单；
2. 通过 coverage 覆盖表维护「按原录音位置去重」的占用区间；
3. 事务内复查 used_ms <= quota_ms，超额即整体 ROLLBACK，实现整单退回。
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

Segment = tuple[int, int]  # 左闭右开 [start_ms, end_ms)


# ---------------------------------------------------------------- 区间工具

def normalize_segments(segments: Iterable[Segment]) -> list[Segment]:
    """排序并合并重叠/相邻的左闭右开区间，得到互不重疊的规范形式。"""
    out: list[list[int]] = []
    for s, e in sorted(segments):
        if out and s <= out[-1][1]:
            if e > out[-1][1]:
                out[-1][1] = e
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def covered_by(segments: Sequence[Segment], union: Sequence[Segment]) -> bool:
    """判断规范化的 segments 是否每一段都完整落在规范化的 union 之内。"""
    j = 0
    for s, e in segments:
        while j < len(union) and union[j][1] <= s:
            j += 1
        if j >= len(union) or union[j][0] > s or union[j][1] < e:
            return False
    return True


def _sweep(
    rows: Sequence[tuple[int, int, int]],
    segments: Sequence[Segment],
    delta: int,
) -> tuple[list[tuple[int, int, int]], int]:
    """在受影响范围内重算覆盖区间。

    rows: 现有互不重疊的覆盖行 (start, end, ref_count)；
    segments: 规范化的待加/待减区间；delta = +1 或 -1。
    返回 (新的互不重疊覆盖行, used_ms 变化量)。
    """
    points: set[int] = set()
    for s, e, _ in rows:
        points.add(s)
        points.add(e)
    for s, e in segments:
        points.add(s)
        points.add(e)
    pts = sorted(points)

    new_rows: list[list[int]] = []
    used_delta = 0
    for a, b in zip(pts, pts[1:]):
        if a >= b:
            continue
        base = 0
        for s, e, c in rows:
            if s <= a < e:
                base = c
                break
        add = 0
        for s, e in segments:
            if s <= a < e:
                add += 1
        new = base + delta * add
        if new < 0:
            raise RuntimeError("coverage ref_count 出现负值，数据不一致")
        if base == 0 and new > 0:
            used_delta += b - a
        elif base > 0 and new == 0:
            used_delta -= b - a
        if new > 0:
            if new_rows and new_rows[-1][1] == a and new_rows[-1][2] == new:
                new_rows[-1][1] = b
            else:
                new_rows.append([a, b, new])
    return [(s, e, c) for s, e, c in new_rows], used_delta


def adjust_coverage(
    conn: sqlite3.Connection,
    interview_id: int,
    segments: Sequence[Segment],
    delta: int,
) -> int:
    """对访谈应用 +1/-1 覆盖调整，并同步 interviews.used_ms。返回 used_ms 变化量。"""
    if not segments:
        return 0
    lo = min(s for s, _ in segments)
    hi = max(e for _, e in segments)
    # 只读取与本次区间相交（或相邻）的覆盖行，而非扫描全部单据。
    rows = [
        (r["start_ms"], r["end_ms"], r["ref_count"])
        for r in conn.execute(
            "SELECT start_ms, end_ms, ref_count FROM coverage "
            "WHERE interview_id = ? AND start_ms <= ? AND end_ms >= ? "
            "ORDER BY start_ms",
            (interview_id, hi, lo),
        )
    ]
    new_rows, used_delta = _sweep(rows, segments, delta)
    conn.execute(
        "DELETE FROM coverage WHERE interview_id = ? AND start_ms <= ? AND end_ms >= ?",
        (interview_id, hi, lo),
    )
    conn.executemany(
        "INSERT INTO coverage (interview_id, start_ms, end_ms, ref_count) VALUES (?, ?, ?, ?)",
        [(interview_id, s, e, c) for s, e, c in new_rows],
    )
    if used_delta:
        conn.execute(
            "UPDATE interviews SET used_ms = used_ms + ? WHERE id = ?",
            (used_delta, interview_id),
        )
    return used_delta


# ---------------------------------------------------------------- 查询组装

def _interview_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "duration_ms": row["duration_ms"],
        "quota_ms": row["quota_ms"],
        "used_ms": row["used_ms"],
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
        # 释放批准额度，再让实播片段永久占额。
        adjust_coverage(conn, interview_id, approved, -1)
        adjust_coverage(conn, interview_id, norm, +1)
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
    """撤销未结单的单据，释放其批准额度。"""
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
