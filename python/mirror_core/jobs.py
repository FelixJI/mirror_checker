"""本地诊断任务。完整 ZIP 和结果随事务保存，进程重启可继续排队。"""
from __future__ import annotations

import datetime
import html
import io
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import uuid
import zipfile
from contextlib import closing
from functools import cached_property

from .canonical import canonical_json_bytes, canonical_sha256, sha256_hex
from .comparison import archived_report, check_report_paths, compare_reports, report_summary
from .contracts import ContractError
from .session import SessionPackage

LIMIT = 128 * 1024 * 1024
ROOT = Path(__file__).resolve().parents[2]


def pack(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


def example(name):
    from .station import make_station
    return pack({"station.json": canonical_json_bytes(make_station(name))})


def inspect_input(data):
    if len(data) > LIMIT:
        raise ContractError("输入超过 128 MiB")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if len(archive.infolist()) > 4096 or sum(i.file_size for i in archive.infolist()) > LIMIT:
                raise ContractError("解压后超过 128 MiB 或条目过多")
            if archive.namelist() == ["station.json"]:
                info = archive.getinfo("station.json")
                if info.file_size > 8 * 1024 * 1024:
                    raise ContractError("模拟站点超过 8 MiB")
                doc = json.loads(archive.read(info))
                if not isinstance(doc, dict) or doc.get("provenance") != "synthetic":
                    raise ContractError("station.json 仅接受 synthetic")
                frames = doc.get("frames")
                if not isinstance(frames, list) or not all(isinstance(f, dict) and isinstance(f.get("pattern"), str) for f in frames):
                    raise ContractError("模拟配方缺少帧或图案")
                return doc, {"kind": "simulation", "station_id": doc.get("station_id")}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.zip"
            path.write_bytes(data)
            session = SessionPackage.open(path)
            return None, dict(session.summary(), kind="session", recipe_hash=session.recipe["recipe_hash"],
                              calibration_id=session.calibration_id)
    except (zipfile.BadZipFile, RuntimeError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise ContractError(f"输入包无效：{exc}") from exc


def analyze(data, parameters):
    doc, summary = inspect_input(data)
    report = dict(source=summary, support_status="diagnostic", quantitative=False, parameters=parameters)
    if doc is None:
        report.update(status="inspection_only", reason="仅完成会话契约检查，实测光学求解待 G0")
        return report, None
    from .station import replay_station
    from .observation import observe_station
    result = replay_station(doc)
    report.update(status="synthetic", quality=result["quality"], fit=result["fit"],
                  observation=observe_station(doc, **parameters))
    return report, result


def report_zip(report):
    body = html.escape(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    page = ('<!doctype html><html lang="zh"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>镜面诊断报告</title><style>body{max-width:850px;margin:5% auto;padding:16px;'
            'font:16px system-ui;color:#143335}pre{white-space:pre-wrap;overflow-wrap:anywhere;'
            'background:#edf4f2;padding:20px}</style><h1>镜面诊断报告</h1>'
            '<p>仅供诊断 · 未授予定量资格</p><pre>' + body + '</pre></html>')
    return pack({"report.json": canonical_json_bytes(report), "report.html": page.encode()})


class Jobs:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.commit = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        self.lock = sha256_hex((ROOT / "python/requirements-lock.txt").read_bytes())

    @cached_property
    def db(self) -> Path:
        # 首次提交先核对输入。错误包不创建空输出目录，历史查询与恢复仍按需打开任务库。
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / "jobs.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sources (digest TEXT PRIMARY KEY, data BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, inputs TEXT UNIQUE, params TEXT, created TEXT,
                    status TEXT, error TEXT, report BLOB, result BLOB
                );
            """)
        return path

    def submit(self, data, eye=1.0, target=1.0):
        if not all(math.isfinite(x) and 0.01 <= x <= 100 for x in (eye, target)):
            raise ContractError("观察距离和目标距离须在 0.01 至 100 米之间")
        doc, summary = inspect_input(data)
        params = dict(eye_distance_m=float(eye), target_distance_m=float(target))
        digest = sha256_hex(data)
        inputs = dict(session_sha256=digest, recipe_hash=summary.get("recipe_hash") or
                      canonical_sha256([f["pattern"] for f in doc["frames"]]), calibration_id=summary.get("calibration_id"),
                      parameter_hash=canonical_sha256(params), code_commit=self.commit,
                      dependency_lock_sha256=self.lock)
        key = canonical_json_bytes(inputs).decode()
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT OR IGNORE INTO sources VALUES (?,?)", (digest, data))
            db.execute("INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,'queued',NULL,NULL,NULL)",
                       (uuid.uuid4().hex, key, json.dumps(params), now))
            db.execute("UPDATE jobs SET status='queued',error=NULL WHERE inputs=? AND status='failed'", (key,))
            return db.execute("SELECT id FROM jobs WHERE inputs=?", (key,)).fetchone()[0]

    def list(self, *, summaries=False):
        column = "report" if summaries else "NULL"
        with closing(sqlite3.connect(self.db)) as db:
            rows = db.execute(f"SELECT id,inputs,params,created,status,error,{column} FROM jobs ORDER BY rowid DESC")
            jobs = []
            for i, k, p, t, s, e, report in rows:
                job = dict(schema_version="1.0.0", job_id=i, input=json.loads(k), parameters=json.loads(p),
                           created_utc=t, status=s, support_status="diagnostic", error=e or "")
                if summaries:
                    job["result_kind"], job["source_label"] = report_summary(job, report)
                jobs.append(job)
            return jobs

    def report(self, job_id):
        report = self._bound_report(job_id)
        check_report_paths(report)
        return report

    def compare(self, baseline, current):
        # 两份均需核对光路，同时保留可核实的条件差异。
        return compare_reports(self._bound_report(baseline), self._bound_report(current))

    def _bound_report(self, job_id):
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT status,inputs,params,created,report FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise ContractError("找不到任务，请刷新历史并重新选择。")
        if row[0] in ("queued", "running"):
            raise ContractError("任务尚未完成，请等待分析结束后重试。")
        if row[0] != "succeeded":
            raise ContractError("任务失败或已取消，请检查原包并重试，或换选已完成的任务。")
        return archived_report(job_id, *row[1:])

    def read(self, job_id, kind):
        columns = {"report": "report", "result": "result", "source": "data"}
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute(f"""SELECT {columns[kind]} FROM jobs JOIN sources
                ON sources.digest=json_extract(inputs,'$.session_sha256') WHERE id=?""", (job_id,)).fetchone()
            if not row or row[0] is None:
                raise ContractError("任务或结果不可用")
            return row[0]

    def process(self, job_id):
        # 独立连接只持有该任务的锁。进程退出由操作系统释放，不影响其他任务入队。
        key = uuid.UUID(hex=job_id).hex
        with closing(sqlite3.connect(self.db.with_name(key + ".lease"), timeout=0)) as lease:
            try:
                lease.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    return
                raise
            self._process(key)

    def _process(self, job_id):
        with closing(sqlite3.connect(self.db)) as db:
            with db:
                changed = db.execute("UPDATE jobs SET status='running' WHERE id=? AND status IN ('queued','running')", (job_id,))
                if not changed.rowcount:
                    return
            try:
                job = next(j for j in self.list() if j["job_id"] == job_id)
                data = self.read(job_id, "source")
                inputs = job["input"]
                if (sha256_hex(data) != inputs["session_sha256"] or self.commit != inputs["code_commit"]
                        or self.lock != inputs["dependency_lock_sha256"]
                        or canonical_sha256(job["parameters"]) != inputs["parameter_hash"]):
                    raise ContractError("原包、代码或参数已改变，请重新提交")
                report, result = analyze(data, job["parameters"])
                report.update(job_id=job_id, input=inputs, created_utc=job["created_utc"])
                with db:
                    db.execute("UPDATE jobs SET status='succeeded',report=?,result=? WHERE id=?",
                               (canonical_json_bytes(report), canonical_json_bytes(result) if result else None, job_id))
            except Exception as exc:
                with db:
                    db.execute("UPDATE jobs SET status='failed',error=? WHERE id=?", (str(exc), job_id))

    def recover(self):
        return [j["job_id"] for j in reversed(self.list()) if j["status"] in ("queued", "running")]
