"""区间工具：左闭右开 [start_ms, end_ms) 的规范化、覆盖判断与差集。"""

from __future__ import annotations

from typing import Iterable, Sequence

Segment = tuple[int, int]  # 左闭右开 [start_ms, end_ms)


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


def subtract_segments(base: Sequence[Segment], sub: Sequence[Segment]) -> list[Segment]:
    """base 中减去 sub 覆盖的部分，返回规范化结果（用于「批准区间减去已实播」）。"""
    out: list[Segment] = []
    for s, e in normalize_segments(base):
        cur = s
        for x, y in normalize_segments(sub):
            if y <= cur or x >= e:
                continue
            if x > cur:
                out.append((cur, min(x, e)))
            cur = max(cur, y)
            if cur >= e:
                break
        if cur < e:
            out.append((cur, e))
    return out


def interval_length(segments: Iterable[Segment]) -> int:
    """区间并集的总长度（自动处理重叠）。"""
    return sum(e - s for s, e in normalize_segments(segments))
