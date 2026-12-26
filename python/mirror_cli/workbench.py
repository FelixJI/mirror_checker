"""仅绑定环回地址。页面和命令行使用同一归档与回放路径。"""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.resources import files
import json
import re
from urllib.parse import urlsplit, parse_qs
import zipfile

from mirror_core.contracts import ContractError
from mirror_core.jobs import Jobs, LIMIT, example, inspect_input, report_zip
from mirror_core.optics.cases import CASES


class Handler(BaseHTTPRequestHandler):
    def _reply(self, data, mime="application/json", status=200):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if mime == "application/zip":
            filename = "station.zip"
            if self.path.endswith("/report.zip"):
                filename = "report.zip"
            elif self.path.endswith("/source.zip"):
                filename = "source.zip"
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _allowed(self):
        address = f"127.0.0.1:{self.server.server_port}"
        return (self.headers.get("Host") == address and
                self.headers.get("Origin", "http://" + address) == "http://" + address)

    def do_GET(self):
        if not self._allowed():
            return self.send_error(403)
        jobs = self.server.jobs
        if self.path == "/":
            return self._reply(self.server.page, "text/html; charset=utf-8")
        if self.path == "/jobs":
            return self._reply(jobs.list(summaries=True))
        if self.path.startswith("/compare/"):
            match = re.fullmatch(r"/compare/([0-9a-f]{32})/([0-9a-f]{32})", self.path)
            if not match:
                return self._reply({"error": "任务编号无效，请从历史中重新选择基准和当前任务。"}, status=400)
            try:
                return self._reply(jobs.compare(match[1], match[2]))
            except ValueError as exc:
                return self._reply({"error": str(exc)}, status=400)
        if self.path == "/cases":
            return self._reply({name: case.description for name, case in CASES.items()})
        match = re.fullmatch(r"/example/([a-z_]+)\.zip", self.path)
        if match and match[1] in CASES:
            return self._reply(example(match[1]), "application/zip")
        capture = re.fullmatch(r"/([0-9a-f]{32})/capture(?:/(0|[1-9][0-9]{0,3})\.raw8)?", self.path)
        if capture:
            try:
                if capture[2] is None:
                    return self._reply(jobs.capture_frames(capture[1]))
                data = jobs.capture_frame(capture[1], int(capture[2]))
                return self._reply(data, "application/octet-stream")
            except ValueError as exc:
                return self._reply({"error": str(exc)}, status=400)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # 切换任务或翻帧时浏览器主动取消旧请求。
                return
        frames = re.fullmatch(r"/([0-9a-f]{32})/frames", self.path)
        if frames:
            try:
                doc, _ = inspect_input(jobs.read(frames[1], "source"))
                if doc is None:
                    return self.send_error(404)
                return self._reply(doc["frames"])
            except ValueError as exc:
                return self._reply({"error": str(exc)}, status=400)
        match = re.fullmatch(r"/([0-9a-f]{32})/(source.zip|report.zip|report.json|result.json)", self.path)
        if match:
            try:
                if match[2] == "report.json":
                    return self._reply(jobs.report(match[1]))
                if match[2] == "report.zip":
                    data = report_zip(jobs.report(match[1]))
                else:
                    data = jobs.read(match[1], match[2].split(".")[0])
                return self._reply(data, "application/zip" if self.path.endswith(".zip") else "application/json")
            except ValueError as exc:
                return self._reply({"error": str(exc)}, status=404)
        self.send_error(404)

    def do_POST(self):
        if not self._allowed() or self.headers.get_content_type() != "application/zip":
            return self.send_error(403)
        url = urlsplit(self.path)
        if url.path != "/jobs":
            return self.send_error(404)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= LIMIT:
                raise ValueError("请上传 128 MiB 以内的 ZIP")
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError("上传中断，请重试")
            query = parse_qs(url.query)
            job_id = self.server.jobs.submit(data, float(query["eye"][0]), float(query["target"][0]))
            self.server.worker.submit(self.server.jobs.process, job_id)
            self._reply({"job_id": job_id}, status=202)
        except (KeyError, ValueError, OverflowError, OSError, TypeError) as exc:
            self._reply({"error": str(exc)}, status=400)


class Workbench(HTTPServer):
    def __init__(self, *args, **kwargs):
        try:
            self.page = files("mirror_cli").joinpath("workbench.html").read_bytes()
            if not self.page.strip():
                raise ValueError("工作台页面为空")
        except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
            raise ContractError("缺少工作台页面，请使用完整的离线包或重新取得仓库文件。") from exc
        super().__init__(*args, **kwargs)

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(30)
        return sock, addr


def serve(port, directory):
    with Workbench(("127.0.0.1", port), Handler) as server, ThreadPoolExecutor(max_workers=1) as worker:
        server.jobs = Jobs(directory)
        server.worker = worker
        for job_id in server.jobs.recover():
            worker.submit(server.jobs.process, job_id)
        print(f"镜面工作台 http://127.0.0.1:{server.server_port}/", flush=True)
        print(f"程序提交 {server.jobs.commit}，任务保存在 {server.jobs.directory.resolve()}。按 Ctrl+C 停止。", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
