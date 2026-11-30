"""Run the visual reply editor on this computer using the actual Python renderer."""
from __future__ import annotations

import argparse
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from subprocess import TimeoutExpired
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock

import yaml

from fixtures import all_cases
from run_eval import ROOT, _compare_ref, _current_source, _render_html, _replay, _report

sys.path.insert(0, str(ROOT / "runtime"))
from rn.presentation.config import DEFAULT_PATH, validate_config


class EditConflict(ValueError):
    pass


def _yaml(config: dict) -> str:
    return yaml.safe_dump(config, allow_unicode=True, sort_keys=False, width=120)


class Studio:
    def __init__(self, path: Path, refs: tuple[str, ...] = ()):
        self.path = path
        self.cases = all_cases()
        self.references = {ref: _compare_ref(ref) for ref in refs}
        self.token = token_urlsafe(24)
        self.lock = Lock()

    def read(self) -> tuple[dict, str]:
        data = self.path.read_bytes()
        return validate_config(yaml.safe_load(data)), sha256(data).hexdigest()

    def preview(self, draft: dict) -> dict:
        config = validate_config(draft)
        with TemporaryDirectory(prefix="recruiter-preview-") as directory:
            candidate = Path(directory) / "presentation.yaml"
            candidate.write_text(_yaml(config), encoding="utf-8")
            current = _replay(ROOT / "runtime", config=candidate)
        current["source"] = _current_source()
        return _report(self.cases, {"当前": current, **self.references})

    def save(self, draft: dict, revision: str) -> tuple[dict, str]:
        with self.lock:
            if self.read()[1] != revision:
                raise EditConflict("YAML 已被其他编辑修改。请刷新页面后重新编辑。")
            config = validate_config(draft)
            report = self.preview(config)
            current = report["versions"]["当前"]
            failures = [row for row in current["cases"] if row["status"] != "pass"]
            if failures:
                details = " | ".join(f"{row['id']} {'、'.join(row['issues'])}" for row in failures[:3])
                raise ValueError(f"{len(failures)} 项回归未通过，未保存。{details}")
            if self.read()[1] != revision:
                raise EditConflict("回归期间 YAML 被修改。请刷新页面后重新编辑。")
            text = _yaml(config)
            with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=self.path.parent, delete=False) as handle:
                handle.write(text)
                replacement = Path(handle.name)
            try:
                replacement.chmod(self.path.stat().st_mode & 0o777)
                replacement.replace(self.path)
            finally:
                replacement.unlink(missing_ok=True)
            current["source"] = _current_source()
            return report, sha256(text.encode("utf-8")).hexdigest()

    def page(self) -> str:
        draft, revision = self.read()
        report = self.preview(draft)
        report["editor"] = {"config": draft, "revision": revision, "token": self.token}
        return _render_html(report)


def make_server(studio: Studio, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def send_content(self, status: int, content: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def send_json(self, status: int, payload: dict) -> None:
            self.send_content(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json")

        def is_local(self) -> bool:
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self) -> None:
            if not self.is_local() or self.path != "/":
                self.send_error(404)
                return
            try:
                self.send_content(200, studio.page().encode("utf-8"), "text/html")
            except (OSError, ValueError, RuntimeError, TimeoutExpired, yaml.YAMLError) as error:
                self.send_content(422, str(error).encode("utf-8"), "text/plain")

        def do_POST(self) -> None:
            token = self.headers.get("X-Studio-Token", "")
            if not self.is_local() or not compare_digest(token.encode(), studio.token.encode()):
                self.send_json(403, {"error": "请从本机工作台发起编辑。"})
                return
            if self.path not in {"/preview", "/save"}:
                self.send_error(404)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if self.headers.get_content_type() != "application/json" or not 0 < size <= 16_384:
                    raise ValueError("配置请求格式错误。")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("配置请求格式错误。")
                if self.path == "/save":
                    report, revision = studio.save(body.get("config"), body.get("revision"))
                    self.send_json(200, {"report": report, "revision": revision})
                else:
                    self.send_json(200, {"report": studio.preview(body.get("config"))})
            except EditConflict as error:
                self.send_json(409, {"error": str(error)})
            except (OSError, ValueError, RuntimeError, TimeoutExpired, yaml.YAMLError) as error:
                self.send_json(422, {"error": str(error)})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="本机端口，0 表示自动选择")
    parser.add_argument("--compare", action="append", default=[], metavar="GIT_REF")
    args = parser.parse_args()
    if len(set(args.compare)) != len(args.compare) or "当前" in args.compare:
        parser.error("对照版本名称重复。")
    try:
        with make_server(Studio(DEFAULT_PATH, tuple(args.compare)), args.port) as server:
            print(f"招聘娜回复编辑器 http://127.0.0.1:{server.server_port}/", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, RuntimeError, TimeoutExpired) as error:
        parser.exit(2, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
