"""A stand-in for the CompanyStack API: auth, paging, retries, errors, CSV.

Keys: cs_test (paid), cs_free (Free: search ignores offset, Starter endpoints 403).
"""
from __future__ import annotations

import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, unquote, urlsplit

COMPANIES = [{"company_number": str(10000000 + i), "company_name": f"EXAMPLE {i} LIMITED", "company_status": "active"} for i in range(25)]
CHANGES = [{"id": f"chg_{i + 1}", "company_number": str(10000000 + i), "change_type": "added"} for i in range(7)]


class MockServer:
    def __init__(self) -> None:
        self.seen: List[Dict[str, Any]] = []
        self.failure: Optional[Dict[str, Any]] = None
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, payload: Any, headers: Optional[Dict[str, str]] = None, content_type: str = "application/json") -> None:
                data = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-RateLimit-Limit", "60")
                self.send_header("X-RateLimit-Remaining", "59")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _handle(self) -> None:
                parts = urlsplit(self.path)
                path = parts.path
                query = dict(parse_qsl(parts.query))
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                mock.seen.append({"method": self.command, "path": path, "query": query, "headers": dict(self.headers), "body": body})

                if path == "/samples/index.json":
                    return self._send(200, {"schema": 1, "companies": []})
                if mock.failure and mock.failure["times"] > 0:
                    mock.failure["times"] -= 1
                    status, retry = mock.failure["status"], mock.failure.get("retry_after")
                    payload = ({"error": "Rate limit exceeded", "code": "rate_limited", "retry_after_seconds": int(retry or 1),
                                "upgrade_url": "https://companystack.co.uk/pricing?product=api"}
                               if status == 429 else {"error": "Companies House is not responding right now.", "code": "upstream_unavailable"})
                    extra = {"Retry-After": retry} if retry is not None else {}
                    if mock.failure.get("journaled"):
                        extra["X-Request-Journaled"] = "true"
                    return self._send(status, payload, extra or None)

                key = (self.headers.get("Authorization") or "").replace("Bearer ", "")
                if not key:
                    return self._send(401, {"error": "Authentication required"})
                free = key == "cs_free"

                if path == "/company/search":
                    limit = min(int(query.get("limit", 20)), 10 if free else 100)
                    offset = 0 if free else int(query.get("offset", 0))
                    return self._send(200, {"total": len(COMPANIES), "total_capped": False, "limit": limit, "offset": offset, "results": COMPANIES[offset:offset + limit]})
                m = re.match(r"^/company/([A-Z0-9]+)$", path)
                if m:
                    if m.group(1) == "99999999":
                        return self._send(404, {"error": "Company not found"})
                    return self._send(200, {"company_number": m.group(1), "company_name": "TESCO PLC", "company_status": "active"})
                if path.startswith("/intelligence/health/"):
                    if free:
                        return self._send(403, {"error": "This endpoint needs the Starter API plan or above", "code": "plan_upgrade_required",
                                                "upgrade_url": "https://companystack.co.uk/pricing?product=api"})
                    return self._send(200, {"overall_score": 85, "grade": "A", "risk_level": "very_low"})
                if path == "/kyb/check" and self.command == "POST":
                    return self._send(200, {"check_id": "kyb_3f9a1c0d5e7b2a4c6d8e0f12", "company_number": body["company_number"], "outcome": "pass",
                                            "reason_codes": [], "checks": [], "checked_at": "2026-09-30T10:00:00.000Z"})
                if path == "/changes":
                    start = int(base64.urlsafe_b64decode(query["cursor"] + "==").decode()) if query.get("cursor") else 0
                    limit = int(query.get("limit", 3))
                    data = CHANGES[start:start + limit]
                    nxt = start + len(data)
                    cursor = base64.urlsafe_b64encode(str(nxt).encode()).decode().rstrip("=")
                    return self._send(200, {"data": data, "next_cursor": cursor, "has_more": nxt < len(CHANGES)})
                if re.match(r"^/lists/\d+/export\.csv$", path):
                    return self._send(200, "company_number,company_name\n00445790,TESCO PLC\n", content_type="text/csv; charset=utf-8")
                if re.match(r"^/lists/\d+/items$", path) and self.command == "POST":
                    return self._send(201, {"added": [i["company_number"] for i in body["items"]], "updated": [], "already_on_list": [], "not_found": [], "over_limit": []})
                m = re.match(r"^/psc/network/(.+)$", path)
                if m:
                    return self._send(200, {"search_name": unquote(m.group(1)).upper(), "companies": []})
                return self._send(404, {"error": "Not found"})

            do_GET = _handle
            do_POST = _handle
            do_PATCH = _handle
            do_DELETE = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def fail_next(self, status: int, times: int, retry_after: Optional[str] = None, journaled: bool = False) -> None:
        self.failure = {"status": status, "times": times, "retry_after": retry_after, "journaled": journaled}

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
