#!/usr/bin/env python3
"""Read-only daily report of observed traffic; not a provider billing statement."""
import argparse
import datetime as dt
import json
import math
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_PATH = Path.home() / ".dsh/state/ai-egress-traffic-live.jsonl"
KINDS = ("isolated_proxy", "production_http", "provider_healthcheck")
QUALITIES = ("measured", "partial", "unknown")
FIELDS = {
    "isolated_proxy": ("upload_bytes", "download_bytes"),
    "production_http": ("request_headers", "upload_body", "response_headers", "download_body"),
    "provider_healthcheck": (),
}
DIRECTIONS = {
    "isolated_proxy": {"上行": ("upload_bytes",), "下行": ("download_bytes",)},
    "production_http": {"上行": ("request_headers", "upload_body"),
                        "下行": ("response_headers", "download_body")},
    "provider_healthcheck": {},
}


def parse_record(line):
    """Validate a line; return timestamp, kind, quality and nullable byte fields."""
    obj = json.loads(line)
    if not isinstance(obj, dict):
        raise ValueError("record is not an object")
    timestamp, kind, quality = obj.get("timestamp"), obj.get("kind"), obj.get("quality")
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
        raise ValueError("invalid timestamp")
    when = dt.datetime.fromtimestamp(timestamp, TZ)
    if kind not in KINDS or quality not in QUALITIES:
        raise ValueError("invalid kind or quality")
    if kind == "provider_healthcheck" and quality != "unknown":
        raise ValueError("invalid healthcheck quality")
    source = obj.get("bytes") if kind == "production_http" else obj
    if not isinstance(source, dict):
        raise ValueError("missing byte fields")
    values = {}
    for field in FIELDS[kind]:
        if field not in source:
            raise ValueError("missing byte field")
        value = source[field]
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("invalid byte field")
        values[field] = value
    return when, kind, quality, values


def summarize(path, day, since=None):
    """Summarize one local day, optionally filtering at an inclusive instant."""
    groups = {kind: {"counts": {q: 0 for q in QUALITIES},
                     "fields": {f: {"known_bytes": 0, "known_count": 0, "unknown_count": 0}
                                for f in FIELDS[kind]},
                     "directions": {d: {"known_bytes": 0, "known_values": 0, "incomplete_records": 0}
                                    for d in DIRECTIONS[kind]}} for kind in KINDS}
    damaged = 0
    first = None
    with open(path, "rb") as stream:
        for line in stream:
            try:
                when, kind, quality, values = parse_record(line.decode("utf-8"))
            except (ValueError, TypeError, OverflowError, OSError, UnicodeError):
                damaged += 1
                continue
            if first is None or when < first:
                first = when
            if when.date() != day or (since is not None and when < since):
                continue
            group = groups[kind]
            group["counts"][quality] += 1
            for direction, fields in DIRECTIONS[kind].items():
                item = group["directions"][direction]
                present = [values[field] for field in fields if values[field] is not None]
                item["known_bytes"] += sum(present)
                item["known_values"] += len(present)
                item["incomplete_records"] += len(present) != len(fields)
            for field, value in values.items():
                item = group["fields"][field]
                if value is None:
                    item["unknown_count"] += 1
                else:
                    item["known_bytes"] += value
                    item["known_count"] += 1
    return {"date": day.isoformat(), "timezone": "Asia/Shanghai",
            "earliest_valid_record": first.isoformat() if first else None,
            "since": since.isoformat() if since is not None else None,
            "damaged_lines": damaged, "groups": groups}


def render(report):
    lines = [f"日期：{report['date']}（{report['timezone']}）",
             f"文件最早有效记录：{report['earliest_valid_record'] or '未知（无有效记录）'}",
             f"筛选起点（含此时刻）：{report['since'] or '未指定'}",
             f"损坏/无法识别的行（整个文件，不受筛选影响）：{report['damaged_lines']}"]
    first = report["earliest_valid_record"]
    midnight = dt.datetime.combine(dt.date.fromisoformat(report["date"]), dt.time(), TZ)
    since = dt.datetime.fromisoformat(report["since"]) if report["since"] else None
    if since is not None and since > midnight:
        lines.append("筛选造成历史盲区：当天零点至筛选起点前的记录不计入汇总。")
    if first is None or dt.datetime.fromisoformat(first) > midnight:
        lines.append("历史盲区：当天零点至最早有效记录前无可见记录；实际计量起点和完整性无法证明。")
    else:
        lines.append("覆盖提示：最早有效记录不晚于当天零点，但不能证明期间没有缺漏。")
    for kind, group in report["groups"].items():
        lines.append(f"\n{kind}（独立口径，不与其他口径相加）")
        lines.append("  质量计数：" + "，".join(f"{q}={group['counts'][q]}" for q in QUALITIES))
        for direction, item in group["directions"].items():
            known = f"{item['known_bytes']} B" if item["known_values"] else "未知（无已知值）"
            lines.append(f"  {direction}已知部分：{known}；不完整 {item['incomplete_records']} 条（不代表完整总量）")
        for field, item in group["fields"].items():
            known = f"{item['known_bytes']} B" if item["known_count"] else "未知（无已知值）"
            lines.append(f"  {field}：已知部分 {known}；已知 {item['known_count']} 条，未知 {item['unknown_count']} 条")
        if kind == "production_http":
            lines.append("  上行字段：request_headers + upload_body；下行字段：response_headers + download_body（分别列示，未知不按零计算）。")
        elif kind == "isolated_proxy":
            lines.append("  上行：upload_bytes；下行：download_bytes。")
        else:
            lines.append("  健康检查流量未知，未计入其他口径。")
    lines.append("\n仅为文件内可观测记录；锁竞争、意外退出等可能造成记录丢失，不代表已捕获所有调用，覆盖起点和完整性均无法保证。")
    lines.append("非机场账单，不能证明机场实际计费流量。")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读查看 AI 出口流量日汇总（不能证明机场账单）")
    parser.add_argument("date", nargs="?", help="日期 YYYY-MM-DD，默认 Asia/Shanghai 今天")
    parser.add_argument("--file", type=Path, default=DEFAULT_PATH, help="JSONL 输入文件（默认 ~/.dsh/state/ai-egress-traffic-live.jsonl）")
    parser.add_argument("--since", help="仅计入此时刻及之后的事件，ISO 8601 且必须包含时区")
    args = parser.parse_args(argv)
    try:
        day = dt.date.fromisoformat(args.date) if args.date else dt.datetime.now(TZ).date()
        if args.date and day.isoformat() != args.date:
            raise ValueError("日期须为 YYYY-MM-DD")
    except ValueError:
        parser.error("日期须为有效的 YYYY-MM-DD")
    since = None
    if args.since is not None:
        try:
            since = dt.datetime.fromisoformat(args.since.replace("Z", "+00:00"))
            if since.tzinfo is None or since.utcoffset() is None:
                raise ValueError("timezone required")
        except ValueError:
            parser.error("--since 须为包含时区的有效 ISO 8601 日期时间")
    try:
        print(render(summarize(args.file, day, since)))
    except OSError as exc:
        print(f"无法读取流量记录文件：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
