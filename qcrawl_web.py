"""Local-only HTTP workbench for qcrawl; no third-party dependencies."""
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import queue
import re
import sqlite3
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlsplit

from qcrawl_core import CrawlError, archive_export, connect_archive, has_unmerged, group_cache_path, read_group_cache, settings

ROOT = Path(__file__).resolve().parent
GROUP_ID = re.compile(r"[0-9]{5,24}")
ASSETS = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
          "/app.js": ("app.js", "text/javascript")}
PAGE_SIZE = 60


def clock():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def config():
    path, whitelist, data, delay, ttl = settings()
    return {"path": str(path), "exists": path.exists(), "groups": whitelist,
            "archive_dir": str(data), "group_cache": str(group_cache_path()),
            "directory_delay_ms": delay, "group_cache_ttl_seconds": ttl}


@contextmanager
def archive(data):
    db = connect_archive(data, False)
    try:
        yield db
    finally:
        if db is not None:
            db.close()


def directory():
    _, whitelist, data, _, _ = settings()
    cache = group_cache_path()
    cached = read_group_cache(cache)
    groups = {row["id"]: {**row, "count": 0} for row in cached or []}
    for gid in whitelist:
        groups.setdefault(gid, {"id": gid, "name": gid, "count": 0})
    with archive(data) as db:
        if db is not None:
            for gid, count in db.execute("SELECT group_id, count(*) FROM messages GROUP BY group_id"):
                groups.setdefault(gid, {"id": gid, "name": gid})["count"] = count
        if has_unmerged(db):
            for gid, count in db.execute("SELECT group_id, count(*) FROM unmerged GROUP BY group_id"):
                groups.setdefault(gid, {"id": gid, "name": gid, "count": 0})["unmerged_count"] = count
    for row in groups.values():
        row["whitelisted"] = row["id"] in whitelist
    return {"groups": list(groups.values()), "cached_at": clock_for_path(cache) if cached is not None else None}


def clock_for_path(path):
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
    except OSError:
        return None


def group_id(value):
    if not isinstance(value, str) or not GROUP_ID.fullmatch(value):
        raise ValueError("请输入有效的 QQ 群号")
    return value


def messages(db, gid, term="", before=None):
    if db is None:
        return {"items": [], "next": None}
    clauses = ["group_id=?"]
    params = [gid]
    if before is not None:
        clauses.append("seq < ?")
        params.append(before)
    if term:
        clauses.append("""(instr(lower(json_extract(payload, '$.text')), lower(?)) > 0
                        OR instr(lower(json_extract(payload, '$.sender')), lower(?)) > 0)""")
        params.extend([term, term])
    rows = db.execute(f"""SELECT seq,payload FROM messages WHERE {" AND ".join(clauses)}
                         ORDER BY seq DESC LIMIT ?""", (*params, PAGE_SIZE + 1)).fetchall()
    page = rows[:PAGE_SIZE]
    return {"items": [{"seq": seq, **json.loads(payload)} for seq, payload in reversed(page)],
            "next": page[-1][0] if len(rows) > PAGE_SIZE else None}


def job_args(body):
    if not isinstance(body, dict):
        raise ValueError("无效的任务参数")
    kind = body.get("kind")
    if kind in ("refresh", "doctor"):
        return kind, None, ["list-group", "--refresh", "--json"] if kind == "refresh" else ["doctor"]
    if kind not in ("crawl", "backfill", "delete-archive"):
        raise ValueError("未知任务类型")
    gid = group_id(body.get("group_id"))
    if kind == "delete-archive":
        if body.get("confirm_group_id") != gid:
            raise ValueError("删除归档需要确认目标群号")
        return kind, gid, ["delete-archive", "--group-id", gid, "--yes"]
    args = ["crawl", "--group-id", gid]
    if kind == "backfill":
        args.append("--backfill")
    limit = body.get("limit")
    if limit is not None:
        if kind != "crawl" or type(limit) is not int or not 1 <= limit <= 1000000:
            raise ValueError("消息上限须为 1 到 1000000 的整数，仅适用于续抓")
        args += ["--limit", str(limit)]
    return kind, gid, args


class Jobs:
    """One worker: all QQ operations share the existing QCrawl CLI UI lock."""
    def __init__(self, run=subprocess.run):
        self.run = run
        self.lock = threading.Lock()
        self.pending = queue.Queue()
        self.items = []
        self.number = 0
        threading.Thread(target=self.work, daemon=True).start()

    def list(self):
        with self.lock:
            return [item.copy() for item in reversed(self.items)]

    def submit(self, body):
        kind, gid, args = job_args(body)
        with self.lock:
            active = [j for j in self.items if j["status"] in ("queued", "running")]
            if any(j["kind"] == kind and j["group_id"] == gid for j in active):
                raise ValueError("相同任务已在队列中")
            if gid is not None and any(j["group_id"] == gid and
                                       "delete-archive" in (kind, j["kind"]) for j in active):
                raise ValueError("该群已有归档任务，请等它结束")
            if len(active) >= 8:
                raise ValueError("任务队列已满")
            self.number += 1
            item = {"id": self.number, "kind": kind, "group_id": gid,
                    "status": "queued", "created": clock()}
            self.items.append(item)
            self.items = self.items[-50:]
            self.pending.put((item, args))
            return item.copy()

    def work(self):
        while True:
            item, args = self.pending.get()
            with self.lock:
                item.update(status="running", started=clock())
            try:
                result = self.run([sys.executable, str(ROOT / "qcrawl"), *args],
                                  capture_output=True, text=True, timeout=900, cwd=ROOT)
                status = ("done" if result.returncode == 0 else
                          "uncertain" if result.returncode == 2 and item["kind"] in ("crawl", "backfill") else "failed")
                detail = (result.stderr.strip() or "命令未返回说明")[-2000:] if status != "done" else ""
                count = None
                if status == "done" and item["kind"] in ("crawl", "backfill", "delete-archive"):
                    fields = result.stdout.strip().split("\t", 3)
                    if len(fields) >= 3 and fields[2].isdigit():
                        count = int(fields[2])
                        if item["kind"] == "delete-archive":
                            detail = f"已删除 {count} 条本地归档"
                        else:
                            detail = fields[3] if len(fields) == 4 else "已与本地归档对齐"
                elif status == "done" and item["kind"] == "doctor":
                    detail = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
                elif status == "done" and item["kind"] == "refresh":
                    detail = f"已读取 {len(json.loads(result.stdout))} 个群"
                    if result.stderr.strip():
                        status, detail = "failed", result.stderr.strip()[-2000:]
            except subprocess.TimeoutExpired:
                status, detail, count = "failed", "任务超时，已停止", None
            except (OSError, ValueError) as exc:
                status, detail, count = "failed", str(exc), None
            with self.lock:
                item.update(status=status, detail=detail, count=count, finished=clock())
            self.pending.task_done()


class Handler(BaseHTTPRequestHandler):
    def headers_for(self, status, mime, length=None, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", f"{mime}; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        if length is not None:
            self.send_header("Content-Length", str(length))
        if filename is not None:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()

    def reply(self, payload, status=200):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.headers_for(status, "application/json", len(raw))
        self.wfile.write(raw)

    def dispatch(self, method):
        try:
            host = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != host:
                return self.reply({"error": "请使用服务器显示的本机地址"}, 403)
            target = urlsplit(self.path)
            if method == "POST":
                if self.headers.get("Origin") != f"http://{host}":
                    return self.reply({"error": "拒绝跨站操作"}, 403)
                if target.path != "/api/jobs":
                    return self.reply({"error": "未找到页面"}, 404)
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096 or self.headers.get_content_type() != "application/json":
                    return self.reply({"error": "无效的任务请求"}, 400)
                return self.reply(self.server.jobs.submit(json.loads(self.rfile.read(length))), 202)
            if target.path in ASSETS:
                file, mime = ASSETS[target.path]
                raw = (ROOT / "web" / file).read_bytes()
                self.headers_for(200, mime, len(raw))
                return self.wfile.write(raw)
            if target.path == "/api/config":
                return self.reply(config())
            if target.path == "/api/groups":
                return self.reply(directory())
            if target.path == "/api/jobs":
                return self.reply(self.server.jobs.list())
            if target.path in ("/api/messages", "/api/export"):
                query = parse_qs(target.query)
                gid = group_id(query.get("group", [None])[0])
                _, _, data, _, _ = settings()
                with archive(data) as db:
                    if target.path == "/api/export":
                        if db is None:
                            return self.reply({"error": "尚无本地归档"}, 404)
                        unmerged = query.get("unmerged") == ["1"]
                        suffix = "-unmerged" if unmerged else ""
                        self.headers_for(200, "application/x-ndjson", filename=f"qcrawl-{gid}{suffix}.jsonl")
                        for row in archive_export(db, gid, unmerged):
                            self.wfile.write((json.dumps(row, ensure_ascii=False) + "\n").encode())
                        return
                    term = query.get("q", [""])[0][:200]
                    before = query.get("before", [None])[0]
                    if before is not None:
                        before = int(before)
                        if not -(1 << 63) <= before < (1 << 63):
                            raise ValueError("无效的分页游标")
                    return self.reply(messages(db, gid, term, before))
            return self.reply({"error": "未找到页面"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (CrawlError, ValueError, sqlite3.Error, OSError) as exc:
            return self.reply({"error": str(exc)}, 400 if isinstance(exc, ValueError) else 503)

    def log_message(self, *_):
        # Do not log message search terms.
        pass

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")


def serve(port):
    if not 0 <= port <= 65535:
        raise CrawlError("--port 必须在 0 到 65535 之间")
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        server.jobs = Jobs()
        print(f"qcrawl 工作台：http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
