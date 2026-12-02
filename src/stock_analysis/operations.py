"""Read-only diagnostics and non-overwriting DuckDB backup and restore drills."""

import json
import os
import shutil
from datetime import datetime, timezone
from hashlib import file_digest
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .migrations import schema_version
from .models import DataError
from .storage import MarketStorage


def _digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _manifest(path):
    return path.with_name(path.name + ".backup.json")


def _no_wal(path):
    if path.with_name(path.name + ".wal").exists():
        raise DataError("数据库存在 WAL，须停止写入并完成检查点后再备份")


def _key_summary(storage, con):
    status = storage.status(con)
    bounds = con.execute("SELECT min(trade_date), max(trade_date), count(DISTINCT (symbol, trade_date, adjust, source)) "
                         "FROM daily_prices").fetchone()
    return {"schema_version": status["schema_version"], "counts": status["counts"],
            "daily_start": str(bounds[0]) if bounds[0] else None,
            "daily_end": str(bounds[1]) if bounds[1] else None, "daily_business_keys": bounds[2]}


def _open_summary(path):
    storage = MarketStorage(path)
    with storage.connect_read_only() as con, storage.transaction(con):
        return _key_summary(storage, con)


def _copy_to_temp(source, destination):
    if destination.exists() or destination.is_symlink():
        raise DataError("目标文件已存在，禁止覆盖")
    destination.parent.mkdir(parents=True, exist_ok=True)
    size = source.stat().st_size
    if shutil.disk_usage(destination.parent).free < size + (1024 * 1024):
        raise DataError("目标磁盘空闲空间不足")
    with NamedTemporaryFile(dir=destination.parent, prefix=".research-", delete=False) as stream:
        pending = Path(stream.name)
        try:
            with source.open("rb") as reader:
                shutil.copyfileobj(reader, stream, length=1024 * 1024)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            pending.unlink(missing_ok=True)
            raise
    return pending


def _save_manifest(path, content):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(content, stream, ensure_ascii=False, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())


def publish_new_file(pending, destination):
    # On Windows rename is atomic on the same volume and fails if the target exists.
    if os.name == "nt":
        os.rename(pending, destination)
    else:
        os.link(pending, destination)


def backup_database(storage, destination=None):
    source = storage.path
    default = source.parent / "backups" / f"{source.stem}-{uuid4().hex[:12]}.duckdb"
    destination = Path(destination or default).resolve()
    if destination.suffix.lower() != ".duckdb":
        raise DataError("备份路径须为新的 .duckdb 文件")
    metadata = _manifest(destination)
    if source == destination or metadata.exists():
        raise DataError("需要新的备份和清单路径")
    with storage._lock("write"), storage.connect_read_only() as con, storage.transaction(con):
        _no_wal(source)
        summary = _key_summary(storage, con)
        digest = _digest(source)
        pending = _copy_to_temp(source, destination)
        try:
            if _digest(pending) != digest or _open_summary(pending) != summary:
                raise DataError("备份摘要或关键查询校验失败")
            _no_wal(source)
            if _digest(source) != digest:
                raise DataError("备份期间源数据库发生变化")
            publish_new_file(pending, destination)
        finally:
            pending.unlink(missing_ok=True)
        record = {"status": "VERIFIED", "manifest_version": 1, "source_name": source.name,
                  "backup_name": destination.name, "sha256": digest, "bytes": destination.stat().st_size,
                  "verified_at": datetime.now(timezone.utc).isoformat(), "summary": summary}
        _save_manifest(metadata, record)
    return {**record, "path": str(destination), "manifest": str(metadata)}


def restore_drill(backup, destination=None):
    source = Path(backup).resolve()
    if not source.is_file():
        raise DataError("备份文件不存在")
    target = Path(destination or source.with_name(f"{source.stem}-restore-{uuid4().hex[:8]}.duckdb")).resolve()
    if source == target or target.suffix.lower() != ".duckdb":
        raise DataError("恢复演练需要新的 .duckdb 路径")
    try:
        with _manifest(source).open(encoding="utf-8") as stream:
            record = json.loads(stream.read(128 * 1024))
        if not isinstance(record, dict) or record.get("manifest_version") != 1:
            raise ValueError
    except (OSError, ValueError):
        raise DataError("备份清单缺失或无效") from None
    with MarketStorage(source).connect_read_only() as con, MarketStorage.transaction(con):
        _no_wal(source)
        if (record.get("status") != "VERIFIED" or record.get("backup_name") != source.name
                or _digest(source) != record.get("sha256")
                or _key_summary(MarketStorage(source), con) != record.get("summary")):
            raise DataError("备份与清单不一致")
        pending = _copy_to_temp(source, target)
        try:
            if _digest(pending) != record["sha256"] or _open_summary(pending) != record["summary"]:
                raise DataError("恢复副本未通过摘要和关键查询核对")
            publish_new_file(pending, target)
        finally:
            pending.unlink(missing_ok=True)
    return {"status": "VERIFIED", "path": str(target), "sha256": record["sha256"], "summary": record["summary"]}


def space_status(storage):
    root = next(path for path in [storage.path.parent, *storage.path.parents] if path.exists())
    disk = shutil.disk_usage(root)
    wal = storage.path.with_name(storage.path.name + ".wal")
    return {"database_bytes": storage.path.stat().st_size if storage.path.is_file() else 0,
            "wal_bytes": wal.stat().st_size if wal.is_file() else 0, "disk_free_bytes": disk.free,
            "disk_total_bytes": disk.total}


def _last_backup(storage):
    folder = storage.path.parent / "backups"
    if not folder.is_dir():
        return None
    for candidate in sorted(folder.glob("*.duckdb.backup.json"), key=lambda path: path.stat().st_mtime,
                            reverse=True)[:20]:
        try:
            with candidate.open(encoding="utf-8") as stream:
                record = json.loads(stream.read(128 * 1024))
            if record.get("source_name") == storage.path.name:
                payload = folder / candidate.name.removesuffix(".backup.json")
                present = payload.is_file() and payload.stat().st_size == record.get("bytes")
                return {"name": payload.name, "verified_at": record.get("verified_at"),
                        "state": "MANIFEST_VERIFIED" if present else "MISSING_OR_CHANGED_SIZE"}
        except (ValueError, OSError, AttributeError):
            continue
    return None


def health_details(storage, con):
    version = schema_version(con)
    result = {"space": space_status(storage), "last_backup": _last_backup(storage), "issues": []}
    if version >= 2:
        result["normalized_conflicts"] = con.execute("""
            SELECT count(*) FROM (SELECT 1 FROM api_normalized_records
            GROUP BY source, endpoint_id, symbol, record_key HAVING count(*) > 1)
        """).fetchone()[0]
        attempt_ref = (" OR EXISTS (SELECT 1 FROM collection_attempts a WHERE a.raw_id = r.raw_id)"
                       if version >= 4 else "")
        observed_ref = (" OR EXISTS (SELECT 1 FROM api_record_observations o WHERE o.raw_id = r.raw_id)"
                        if version >= 3 else "")
        result["orphan_responses"] = con.execute(f"""
            SELECT count(*) FROM api_raw_responses r WHERE NOT (
                EXISTS (SELECT 1 FROM api_sync_checkpoints p WHERE p.raw_id = r.raw_id)
                OR EXISTS (SELECT 1 FROM api_normalized_records n WHERE n.raw_id = r.raw_id)
                {attempt_ref} {observed_ref}
            )
        """).fetchone()[0]
    if version >= 4:
        result["collection_metrics"] = dict(zip(("attempts", "success", "failures", "rate_limited", "retried"),
            con.execute("""
                SELECT count(*), count(*) FILTER (WHERE status IN ('SUCCESS','EMPTY')),
                       count(*) FILTER (WHERE status IN ('FAILED','BLOCKED')),
                       count(*) FILTER (WHERE json_extract_string(diagnostics,'$.category')='RATE_LIMITED'),
                       count(*) FILTER (WHERE try_cast(json_extract_string(diagnostics,'$.attempts') AS INT)>1)
                FROM collection_attempts
            """).fetchone()))
        result["collection_metrics"]["cache_hits"] = con.execute("""
            SELECT count(*) FROM api_sync_checkpoints WHERE status='REUSED'
        """).fetchone()[0]
    if version >= 5:
        result["incomplete_research"] = storage.rows(con, """
            SELECT task_id, symbol, state, attempts, last_error FROM research_workflow_tasks
            WHERE state NOT IN ('COMPLETE','BLOCKED') ORDER BY updated_at DESC LIMIT 20
        """)
        result["archive_pending"] = storage.rows(con, """
            SELECT report_version, symbol, state FROM report_archives
            WHERE state <> 'COMPLETE' ORDER BY updated_at DESC LIMIT 20
        """)
        from .archive import verify_archive

        completed = storage.rows(con, """
            SELECT * FROM report_archives WHERE state='COMPLETE' ORDER BY updated_at DESC LIMIT 10
        """)
        for item in completed:
            report = storage._read_evidence(con, ("stock_report", item["symbol"], item["source"],
                                                  item["data_date"], item["report_version"]))
            try:
                if report is None:
                    raise DataError("失去数据库报告引用")
                verify_archive(item, report)
            except (DataError, OSError, UnicodeError, KeyError, TypeError):
                result["issues"].append({"category": "ARCHIVE_CONFLICT", "report_version": item["report_version"]})
        result["archive_checked"] = len(completed)
    return result
