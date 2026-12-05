"""Recoverable Markdown archiving and historic evidence references."""

import json
import os
import re
import shutil
import stat
import subprocess
from datetime import date, datetime, time
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .evidence import encode_evidence
from .migrations import schema_version
from .models import MARKET_TZ, DataError, stock_code
from .operations import publish_new_file
from .quant_results import HISTORY_VERIFICATION_METRIC
from .report_validation import metadata
from .report_evidence import report_data_cutoff
from .storage import MarketStorage

MAX_REPORT_BYTES = 1_000_000
TRACKING = "跟踪档案.md"
SUMMARY_START = "<!-- stock-analysis-tracking-start -->"
SUMMARY_END = "<!-- stock-analysis-tracking-end -->"
INDEX_HEADER = (
    "## 程序归档索引\n\n"
    "| 日期 | 类型 | 核心行情与等级 | 关键价位及风险 | 验证及观察 | 报告 |\n"
    "|---|---|---|---|---|---|\n"
)
HISTORY_LEVEL_LABELS = {"UNTOUCHED": "未触及", "HELD": "触及后守住", "REJECTED": "触及受阻",
                        "TESTING": "收盘在带内", "INVALIDATED": "越过容差失效", "BOUNDARY_PENDING": "越界待确认"}
REPO = Path(__file__).resolve().parents[2]


def _sha(data):
    return sha256(data).hexdigest()


def _safe(path):
    for entry in (path, *path.parents):
        try:
            details = entry.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(details.st_mode) or getattr(details, "st_file_attributes", 0) & 0x400:
            raise DataError("归档路径包含符号链接或目录重定向")
    return path.resolve()


def _safe_component(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f\[\]#]', "_", value).strip(" .")
    return value[:60] or "未命名"


def _security_folder(root, symbol, name=None):
    code, exchange = stock_code(symbol).split(".")
    prefix = f"{exchange}{code}"
    if not root.exists():
        return _safe(root / f"{prefix}_{_safe_component(name)}") if name else None
    matches = sorted(path for path in root.glob(f"{prefix}_*") if path.is_dir())
    if len(matches) > 1:
        raise DataError("同一证券存在多个档案目录，须明确整理归档目标")
    return _safe(matches[0]) if matches else _safe(root / f"{prefix}_{_safe_component(name)}") if name else None


def _bounded_bytes(path):
    with _safe(path).open("rb") as stream:
        value = stream.read(MAX_REPORT_BYTES + 1)
    _check_size(path, value)
    return value


def _check_size(path, value):
    if len(value) > MAX_REPORT_BYTES:
        if path.name == TRACKING:
            raise DataError("跟踪档案超过 1 MB，须整理现有档案后重试")
        raise DataError("历史或归档文件超过大小限制")


def history_refs(storage, root, symbol, end, as_of):
    root = _safe(Path(root).absolute())
    folder = _security_folder(root, symbol)
    result = {"tracking": None, "reports": [], "unavailable": []}
    if folder is None:
        result["unavailable"].append("尚无证券历史档案目录")
        return result
    tracking = folder / TRACKING
    tracking_content = b""
    if tracking.exists():
        try:
            tracking_content = _bounded_bytes(tracking)
            result["tracking"] = {"path": tracking.relative_to(root).as_posix(),
                                  "sha256": _sha(tracking_content), "status": "INDEX_REFERENCE"}
            for referenced in re.findall(r"\]\(<([^<>\r\n]+\.md)>\)", tracking_content.decode("utf-8-sig")):
                if Path(referenced).name != referenced or not (folder / referenced).is_file():
                    result["unavailable"].append(f"索引目标不可用：{Path(referenced).name}")
        except (DataError, OSError, UnicodeError):
            result["unavailable"].append("跟踪档案无法读取")
    else:
        result["unavailable"].append("跟踪档案缺失")
    with storage.connect_read_only() as con:
        linked = {row["report_path"]: row for row in storage.rows(con, """
            SELECT a.report_path, a.markdown_hash, a.report_version, e.fetched_at
            FROM report_archives a JOIN research_evidence e ON e.kind = 'stock_report'
              AND e.symbol = a.symbol AND e.source = a.source AND e.data_date = a.data_date
              AND e.data_version = a.report_version
            WHERE a.archive_root = ? AND a.symbol = ? AND a.state = 'COMPLETE'
              AND a.data_date <= ? AND e.fetched_at <= ?
        """, (str(root), symbol, end, as_of))}
        registered = {row["report_path"]: row for row in storage.rows(con, """
            SELECT report_path, markdown_hash, archive_id, archived_at, data_version, source
            FROM formal_report_archives WHERE archive_root = ? AND symbol = ? AND data_date <= ?
        """, (str(root), symbol, end))} if schema_version(con) >= 7 else {}
    candidates = []
    for path in folder.glob("*.md"):
        match = re.search(r"(\d{4}-\d{2}-\d{2})(?:_修订(\d+))?\.md$", path.name)
        if match:
            try:
                day = date.fromisoformat(match[1])
            except ValueError:
                continue
            if day <= end:
                candidates.append((day, int(match[2] or 1), path))
    for day, _, path in sorted(candidates, reverse=True):
        if len(result["reports"]) >= 3:
            break
        relative = path.relative_to(root).as_posix()
        archive = registered.get(relative)
        if archive and (archive["archived_at"] is None or archive["archived_at"] > as_of):
            if relative not in linked:
                continue
            archive = None
        link = archive or linked.get(relative)
        index_present = f"](<{path.name}>)".encode() in tracking_content
        try:
            content = None if link and _safe(path).stat().st_size > MAX_REPORT_BYTES else _bounded_bytes(path)
            current_hash = _sha(content) if content is not None else None
            if link and current_hash != link["markdown_hash"]:
                result["reports"].append({"path": relative, "date": day, "sha256": current_hash,
                                          "status": "HASH_CONFLICT", "generated_at": None,
                                          "index_present": index_present, "version": None})
                continue
            fields = metadata(content.decode("utf-8-sig"))
            generated = fields.get("报告生成时间", "")
            report_day_matches = (fields["行情基准日"] == day.isoformat() if "行情基准日" in fields
                                  else fields.get("数据截止时间") == report_data_cutoff(day))
            if fields.get("股票代码") != symbol or not report_day_matches or not generated:
                raise DataError("历史报告身份、日期或时点不可核验")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", generated):
                if link:
                    instant = link.get("archived_at") or link["fetched_at"]
                else:
                    instant = datetime.combine(date.fromisoformat(generated), time.max, MARKET_TZ)
            else:
                timestamp = re.search(
                    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[+-]\d{2}:\d{2})?",
                    generated,
                )
                if timestamp is None:
                    raise DataError("历史报告生成时间无效")
                instant = datetime.fromisoformat(timestamp[0])
            if instant.utcoffset() is None:
                instant = instant.replace(tzinfo=MARKET_TZ)
            if instant > as_of:
                continue
        except (DataError, ValueError, OSError):
            result["unavailable"].append(relative)
            continue
        reference = {"path": relative, "date": day, "sha256": current_hash,
                     "status": "VERIFIED" if link else "UNVERIFIED_HISTORICAL", "generated_at": instant,
                     "index_present": index_present, "version": link.get("report_version") if link else None}
        if archive:
            reference.update(version=archive["archive_id"], archive_id=archive["archive_id"],
                             archived_at=archive["archived_at"], data_version=archive["data_version"],
                             source=archive["source"])
        result["reports"].append(reference)
    return result


def _write_with_powershell(path, data):
    executable = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
    if not executable:
        raise DataError("Windows 报告归档需要 PowerShell")
    command = """
$ErrorActionPreference = 'Stop'
$inputStream = [Console]::OpenStandardInput()
$file = [IO.File]::Open($env:STOCK_ANALYSIS_REPORT_PENDING, 'CreateNew', 'Write', 'None')
try {
    $inputStream.CopyTo($file)
    $file.Flush($true)
} finally {
    $file.Dispose()
}
"""
    environment = {**os.environ, "STOCK_ANALYSIS_REPORT_PENDING": str(path)}
    try:
        subprocess.run(
            [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
            input=data, env=environment, capture_output=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise DataError("PowerShell 写入报告失败") from exc


def _atomic_write(path, data, *, replace):
    # The temporary file and destination are on one volume.
    if os.name == "nt":
        pending = path.with_name(f".research-{uuid4().hex}{path.suffix}")
        try:
            _write_with_powershell(pending, data)
        except BaseException:
            pending.unlink(missing_ok=True)
            raise
    else:
        with NamedTemporaryFile(dir=path.parent, prefix=".research-", delete=False) as stream:
            pending = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                stream.close()
                pending.unlink(missing_ok=True)
                raise
    try:
        if replace:
            os.replace(pending, path)
        else:
            publish_new_file(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _index_entry(report, path):
    summary = report["payload"]["manifest"]["tracking"]
    values = [summary[name] for name in ("conclusion", "risk", "observation")]
    values = [re.sub(r"[|<>\r\n]", " ", item) for item in values]
    close = report["payload"]["core_close"]
    levels = report["payload"]["plan_levels"]
    thresholds = "，".join(f"{label} {level['price']} 元" for label, level in (levels or {}).items()
                          if level) or "无可核验价位"
    verification = "预案待后续核验" if levels else "无可核验预案"
    if report.get("kind") == "stock_report":
        thresholds = (f"支撑 {levels['support']['price']} 元，压力 {levels['resistance']['price']} 元"
                      if levels else "无可冻结预案")
        verification = "预案待后续核验" if levels else "无已冻结预案"
    return (f"| {report['data_date']} | 个股盘后分析 | {report['quality_status']} {values[0]} | "
            f"收盘 {close} 元；{thresholds}；{values[1]} | {verification}；{values[2]} | [报告](<{path.name}>) |\n")


def _private_root(root):
    root = _safe(Path(root).absolute())
    if root.is_relative_to(REPO) and not root.is_relative_to(REPO / "data"):
        raise DataError("仓库内私有报告须使用 Git 忽略的 data 路径")
    return root


def verify_archive(item, report):
    root = Path(item["archive_root"])
    target, tracking = _archive_paths(root, item)
    index = _bounded_bytes(tracking).decode("utf-8-sig")
    if (_sha(report["payload"]["markdown"].encode("utf-8")) != item["markdown_hash"] or
            _sha(_bounded_bytes(target)) != item["markdown_hash"] or
            index.count(f"](<{target.name}>)") != 1 or
            _index_entry(report, target).strip() not in index.splitlines()):
        raise DataError("报告与档案未通过最终一致性核验")
    return {**item, "state": "COMPLETE", "path": str(target), "tracking_file": str(tracking)}


def archive_packet_report(storage, report, root, *, clock):
    root = _private_root(root)
    digest = _sha(report["payload"]["markdown"].encode("utf-8"))
    archive_id = encode_evidence([str(root), report["symbol"], report["source"], report["data_date"],
                                  report["data_version"], digest])[0]
    with MarketStorage(root / ".research_output")._lock("archive"):
        with storage.connect() as con, storage.transaction(con):
            if schema_version(con) < 7:
                raise DataError("正式归档需要 V7，请按备份及显式迁移流程升级数据库")
            rows = storage.rows(con, """
                SELECT * FROM formal_report_archives WHERE archive_root = ? AND symbol = ? AND data_date = ?
            """, (str(root), report["symbol"], report["data_date"]))
            item = next((row for row in rows if row["archive_id"] == archive_id), None)
            if item is None:
                item = _reserve_packet_archive(con, report, root, archive_id, digest, rows)
        item["visibility"] = "private"
        if item["archived_at"] is not None:
            return verify_archive(item, report)
        archived = _write_archive(item, report)
        archived_at = clock()
        with storage.connect() as con, storage.transaction(con):
            con.execute("UPDATE formal_report_archives SET archived_at = ? WHERE archive_id = ?",
                        (archived_at, archive_id))
        return {**archived, "archived_at": archived_at}


def _reserve_packet_archive(con, report, root, archive_id, digest, rows):
    folder = _security_folder(root, report["symbol"], metadata(report["payload"]["markdown"])["股票名称"])
    stem = f"{folder.name} {report['data_date']}"
    occupied = {row["report_path"] for row in rows}
    occupied.update(path for (path,) in con.execute("""
        SELECT report_path FROM report_archives WHERE archive_root = ? AND symbol = ? AND data_date = ?
    """, (str(root), report["symbol"], report["data_date"])).fetchall())
    revision = 1
    while True:
        suffix = f"_修订{revision:02}" if revision > 1 else ""
        target = folder / f"{stem}{suffix}.md"
        relative = target.relative_to(root).as_posix()
        if relative not in occupied and (not target.exists() or _sha(_bounded_bytes(target)) == digest):
            break
        if not report["payload"].get("revision_reason"):
            raise DataError("同日修订报告必须说明修订原因")
        revision += 1
    item = {"archive_id": archive_id, "symbol": report["symbol"], "source": report["source"],
            "data_date": report["data_date"], "data_version": report["data_version"], "markdown_hash": digest,
            "rules_fingerprint": report["rules_fingerprint"], "validation_status": "REPORT_VALIDATED",
            "archive_root": str(root), "report_path": relative,
            "tracking_path": (folder / TRACKING).relative_to(root).as_posix(), "archived_at": None}
    con.execute("""
        INSERT INTO formal_report_archives (archive_id, symbol, source, data_date, data_version, markdown_hash,
            rules_fingerprint, validation_status, archive_root, report_path, tracking_path, archived_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, tuple(item.values()))
    return item


def _write_archive(item, report):
    root = Path(item["archive_root"])
    target, tracking = _archive_paths(root, item)
    raw = report["payload"]["markdown"].encode("utf-8")
    _check_size(target, raw)
    report_exists = target.exists()
    if report_exists and _sha(_bounded_bytes(target)) != item["markdown_hash"]:
        raise DataError("正式报告文件已存在且内容冲突，已禁止覆盖")
    represented = _index_entry(report, target)
    if tracking.exists():
        current = _bounded_bytes(tracking).decode("utf-8-sig")
    else:
        current = f"# {report['symbol']} 跟踪档案\n"
    link = f"](<{target.name}>)"
    if current.count(link) > 1 or (link in current and represented.strip() not in current.splitlines()):
        raise DataError("档案已有冲突或重复链接")
    updated = None
    if link not in current:
        if INDEX_HEADER in current:
            index = current.index(INDEX_HEADER) + len(INDEX_HEADER)
            current = current[:index] + represented + current[index:]
        else:
            current = current.rstrip() + "\n\n" + INDEX_HEADER + represented
        updated = _tracking_summary(current, report).encode("utf-8-sig")
        _check_size(tracking, updated)

    if not report_exists:
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(target, raw, replace=False)
        if _sha(_bounded_bytes(target)) != item["markdown_hash"]:
            raise DataError("正式报告文件未通过写入校验")
    if updated is not None:
        _atomic_write(tracking, updated, replace=True)
    return verify_archive(item, report)


def _archive_paths(root, item):
    paths = tuple(_safe(root / item[field]) for field in ("report_path", "tracking_path"))
    if any(not path.is_relative_to(root) for path in paths):
        raise DataError("归档文件超出已确认范围")
    return paths


def _tracking_summary(text, report):
    dates = sorted(re.findall(r"(?m)^\|\s*(\d{4}-\d{2}-\d{2})\s*\|[^\n]*\[报告\]", text))
    fields = metadata(report["payload"]["markdown"])
    current = (f"{SUMMARY_START}\n\n"
               f"- 证券 {report['symbol']} · {_safe_component(fields['股票名称'])}\n"
               f"- 交易所 {fields['所属交易所']}\n"
               f"- 首次及最近索引日期 {dates[0]} / {dates[-1]}\n\n{SUMMARY_END}")
    if SUMMARY_START in text and SUMMARY_END in text:
        first, last = text.index(SUMMARY_START), text.index(SUMMARY_END)
        if first >= last:
            raise DataError("档案摘要标记冲突")
        return text[:first] + current + text[last + len(SUMMARY_END):]
    if SUMMARY_START in text or SUMMARY_END in text:
        raise DataError("档案摘要标记不完整")
    return text.rstrip() + "\n\n" + current + "\n"


def sync_history_tracking(storage, symbol, *, as_of):
    """Replay saved verifications into their tracking files under the archive lock."""
    with storage.connect_read_only() as con:
        if schema_version(con) < 7:
            return {"updated": 0, "issues": []}
        rows = storage.rows(con, """
            SELECT a.*, q.trade_date, q.calculation_version, q.result
            FROM formal_report_archives a JOIN quant_results q
              ON q.symbol = a.symbol AND q.source = a.source
             AND json_extract_string(q.result, '$.report.archive_id') = a.archive_id
             AND json_extract_string(q.result, '$.report.sha256') = a.markdown_hash
            WHERE a.symbol = ? AND a.archived_at <= ? AND q.calculated_at <= ? AND q.metric = ?
            ORDER BY a.archive_root, a.tracking_path, q.trade_date, a.archive_id, q.calculation_version
        """, (symbol, as_of, as_of, HISTORY_VERIFICATION_METRIC))
    groups = {}
    for item in rows:
        groups.setdefault((item["archive_root"], item["tracking_path"]), []).append(item)
    updated, issues = 0, []
    for (root, path), items in groups.items():
        try:
            count, failures = _sync_tracking_file(Path(root), items)
            updated += count
            issues.extend(failures)
        except (DataError, OSError, UnicodeError) as exc:
            issues.append({"path": str(Path(root) / path), "reason": str(exc)})
    return {"updated": updated, "issues": issues}


def history_level_details(event):
    return "、".join(f"{name} {HISTORY_LEVEL_LABELS[level['status']]}" for name, level in event["levels"].items()
                    if level.get("status") in HISTORY_LEVEL_LABELS)


def _sync_tracking_file(root, items):
    with MarketStorage(root / ".research_output")._lock("archive"):
        _, tracking = _archive_paths(root, items[0])
        text = _bounded_bytes(tracking).decode("utf-8-sig")
        lines, markers, issues = [], [], []
        for item in items:
            key = encode_evidence([item["archive_id"], item["trade_date"], item["calculation_version"]])[0]
            marker = f"<!-- history-verification:{key} -->"
            count = text.count(marker)
            if count == 1:
                continue
            try:
                if count > 1:
                    raise DataError("跟踪档案存在重复的历史验证标识")
                target, _ = _archive_paths(root, item)
                if (_sha(_bounded_bytes(target)) != item["markdown_hash"]
                        or text.count(f"](<{target.name}>)") != 1):
                    raise DataError("原始报告或归档索引未通过核验")
            except (DataError, OSError) as exc:
                issues.append({"path": str(root / item["report_path"]), "reason": str(exc)})
                continue
            event = json.loads(item["result"])["events"][0]
            details = history_level_details(event)
            lines.append(f"- {item['trade_date']} 核验《{target.stem}》：{details}。{marker}")
            markers.append(marker)
        if lines:
            heading = "## 历史价位验证"
            section = f"\n\n{heading}\n\n" if heading not in text.splitlines() else "\n"
            content = (text.rstrip() + section + "\n".join(lines) + "\n").encode("utf-8-sig")
            _check_size(tracking, content)
            _atomic_write(tracking, content, replace=True)
            saved = _bounded_bytes(tracking).decode("utf-8-sig")
            if any(saved.count(marker) != 1 for marker in markers):
                raise DataError("历史验证索引未通过核验")
    return len(lines), issues


def record_plan_evaluation(storage, task, evaluation):
    """Update only the companion tracking file for a plan linked to an archived report."""
    archive = task.get("archive")
    if not archive or archive["state"] != "COMPLETE":
        return "NO_LINKED_ARCHIVE"
    report = storage.read_evidence("stock_report", task["symbol"], task["source"],
                                   task["data_date"], task["report_version"])
    if not report or report["payload"]["plan_version"] != evaluation["payload"]["plan_version"]:
        return "NO_LINKED_ARCHIVE"
    root = Path(archive["archive_root"])
    with MarketStorage(root / ".research_output")._lock("archive"):
        item = verify_archive(archive, report)
        tracking = Path(item["tracking_file"])
        text = _bounded_bytes(tracking).decode("utf-8-sig")
        identifier = evaluation["data_version"]
        marker = f"[评价证据:{identifier}]"
        if marker not in text:
            summary = "、".join(f"{row['window']} 日 {row['status']}（样本 {row['sample_count']}）"
                                for row in evaluation["payload"]["windows"])
            line = f"- {evaluation['data_date']} {summary} {marker}\n"
            if "\n## 预案评价\n" in text:
                text = text.rstrip() + "\n" + line
            else:
                text = text.rstrip() + "\n\n## 预案评价\n\n" + line
            updated = text.encode("utf-8-sig")
            _check_size(tracking, updated)
            _atomic_write(tracking, updated, replace=True)
        if _bounded_bytes(tracking).decode("utf-8-sig").count(marker) != 1:
            raise DataError("评价索引未通过核验")
        verify_archive(archive, report)
    return "UPDATED"
