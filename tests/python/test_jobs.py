import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.request import urlopen, Request
from urllib.error import HTTPError
import zipfile

from mirror_cli.workbench import Handler, Workbench
from mirror_core.jobs import Jobs, example, pack
from mirror_core.contracts import ContractError


class JobsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.jobs = Jobs(Path(tmp.name))
        self.data = example("cylinder_pos")

    def test_real_http_roundtrip(self):
        with Workbench(("127.0.0.1", 0), Handler) as server, ThreadPoolExecutor(1) as worker:
            server.jobs = self.jobs
            server.worker = worker
            base = f"http://127.0.0.1:{server.server_port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def upload(eye, origin=base):
                    request = Request(base+f"/jobs?eye={eye}&target=1", data=self.data,
                                      headers={"Content-Type": "application/zip", "Origin": origin})
                    with urlopen(request, timeout=10) as response:
                        return json.load(response)["job_id"]

                with self.assertRaises(HTTPError) as error:
                    upload(1, "https://example.org")
                self.assertEqual(error.exception.code, 403)
                first = upload(1)
                self.assertEqual(first, upload(1))
                self.assertNotEqual(first, upload(2))
                worker.shutdown()
                with urlopen(base + "/" + first + "/report.zip") as response:
                    with zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                        self.assertEqual(set(archive.namelist()), {"report.json", "report.html"})
                        report = json.loads(archive.read("report.json"))
                self.assertFalse(report["quantitative"])
                self.assertGreater(report["observation"]["metrics"]["Mx"], 1)
                self.assertEqual(self.jobs.read(first, "source"), self.data)
                self.assertEqual(len(self.jobs.list()), 2)
            finally:
                server.shutdown()
                thread.join()

    def test_bad_frames_fail_without_losing_archive(self):
        with zipfile.ZipFile(io.BytesIO(self.data)) as archive:
            doc = json.loads(archive.read("station.json"))
        doc["frames"].pop()
        data = pack({"station.json": json.dumps(doc).encode()})
        ident = self.jobs.submit(data)
        self.assertEqual(self.jobs.recover(), [ident])
        self.jobs.process(ident)
        self.assertEqual(self.jobs.list()[0]["status"], "failed")
        self.assertEqual(self.jobs.read(ident, "source"), data)
        with self.assertRaises(ContractError):
            self.jobs.submit(data[:-100])
        with self.assertRaises(ContractError):
            self.jobs.submit(data, float("nan"))
