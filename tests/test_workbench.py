from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from qcrawl_core import connect_archive
from qcrawl_web import Handler, Jobs, messages


class WorkbenchTests(unittest.TestCase):
    def test_messages_paginate_across_zero_and_match_literal_search(self):
        with tempfile.TemporaryDirectory() as temp:
            db = connect_archive(Path(temp), True)
            with db:
                db.executemany("INSERT INTO messages VALUES (?,?,?)", (
                    ("12345", i, json.dumps({"text": "归档 %" if i == -2 else "其他", "sender": "用户"}))
                    for i in range(-3, 67)
                ))
            page = messages(db, "12345")
            self.assertEqual(len(page["items"]), 60)
            older = messages(db, "12345", before=page["next"])
            self.assertEqual([r["seq"] for r in older["items"]], list(range(-3, 7)))
            self.assertEqual([r["seq"] for r in messages(db, "12345", "%")["items"]], [-2])
            db.close()

    def test_cli_delete_requires_confirmation_and_does_not_create_archive(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
            "XDG_CONFIG_HOME": temp, "XDG_DATA_HOME": temp, "XDG_RUNTIME_DIR": temp,
        }):
            command = [str(Path(__file__).resolve().parents[1] / "qcrawl"),
                       "delete-archive", "--group-id", "12345"]
            refused = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True)
            self.assertEqual(refused.returncode, 1)
            self.assertIn(b"--yes", refused.stderr)
            deleted = subprocess.run(command + ["--yes"], capture_output=True, check=True)
            self.assertEqual(deleted.stdout.strip(), b"12345\tdeleted\t0")
            self.assertFalse((Path(temp) / "qcrawl").exists())

    def test_http_local_guard_empty_archive_and_queued_task(self):
        calls = []

        def run(args, **_):
            if "delete-archive" in args:
                return subprocess.run(args, capture_output=True, text=True, timeout=5)
            calls.append(args[-3:])
            return subprocess.CompletedProcess(args, 0, "12345\tupdated\t4\t已到顶部\n", "")

        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
            "XDG_CONFIG_HOME": temp, "XDG_DATA_HOME": temp, "XDG_CACHE_HOME": temp, "XDG_RUNTIME_DIR": temp,
        }), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.jobs = Jobs(run)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            host = f"http://127.0.0.1:{server.server_port}"

            def request(path, body=None, headers=None):
                data = None if body is None else json.dumps(body).encode()
                with urlopen(Request(host + path, data=data, headers=headers or {}), timeout=3) as response:
                    return response.status, json.load(response)

            try:
                self.assertEqual(request("/api/groups")[1]["groups"], [])
                self.assertEqual(request("/api/messages?group=12345")[1]["items"], [])
                with self.assertRaises(HTTPError) as invalid:
                    request("/api/groups", headers={"Host": "example.test"})
                self.assertEqual(invalid.exception.code, 403)
                invalid.exception.close()
                body = {"kind": "crawl", "group_id": "12345"}
                headers = {"Content-Type": "application/json", "Origin": "http://example.test"}
                with self.assertRaises(HTTPError) as invalid:
                    request("/api/jobs", body, headers)
                self.assertEqual(invalid.exception.code, 403)
                invalid.exception.close()
                self.assertEqual(calls, [])
                headers["Origin"] = host
                self.assertEqual(request("/api/jobs", body, headers)[0], 202)
                server.jobs.pending.join()
                self.assertEqual(calls, [["crawl", "--group-id", "12345"]])
                self.assertEqual(request("/api/jobs")[1][0]["count"], 4)
                db = connect_archive(Path(temp) / "qcrawl", True)
                with db:
                    db.executemany("INSERT INTO messages VALUES (?,?,?)",
                                   ((gid, seq, "{}") for gid, seq in
                                    [("12345", -1), ("12345", 1), ("67890", 1)]))
                db.close()
                deletion = {"kind": "delete-archive", "group_id": "12345"}
                with self.assertRaises(HTTPError) as invalid:
                    request("/api/jobs", deletion, headers)
                self.assertEqual(invalid.exception.code, 400)
                invalid.exception.close()
                self.assertEqual(len(request("/api/messages?group=12345")[1]["items"]), 2)
                deletion["confirm_group_id"] = "12345"
                self.assertEqual(request("/api/jobs", deletion, headers)[0], 202)
                server.jobs.pending.join()
                job = request("/api/jobs")[1][0]
                self.assertEqual((job["status"], job["count"]), ("done", 2))
                self.assertEqual(request("/api/messages?group=12345")[1]["items"], [])
                self.assertEqual(len(request("/api/messages?group=67890")[1]["items"]), 1)
            finally:
                server.shutdown()
                thread.join()
