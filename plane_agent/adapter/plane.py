"""Plane REST API v1 client — the ONLY module that talks to Plane.

把散落在 worker 里的 Plane 调用全部收口到这里。Plane 版本升级、接口漂移、
token 失效都只需要改这一个文件。

Supported: Plane Community Edition v1.5.x (REST API at /api/v1).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

# 支持的 Plane 版本范围。adapter 里所有端点按此版本编写。
SUPPORTED_PLANE_VERSIONS = ("1.5",)


class PlaneError(RuntimeError):
    """Plane API 调用失败，带 HTTP 状态码与提示。"""

    def __init__(self, message: str, status: int = 0, hint: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.hint = hint


class PlaneClient:
    """Minimal paginating client for Plane's v1 API."""

    def __init__(
        self,
        base_url: str,
        workspace_slug: str,
        api_token: str,
        timeout: int = 60,
    ) -> None:
        self.base = base_url.rstrip("/")
        self.slug = workspace_slug
        self.token = api_token
        self.timeout = timeout

    # ---- low-level ----

    def _call(
        self,
        method: str,
        path: str,
        body: Optional[dict] = None,
        params: Optional[dict] = None,
    ) -> Any:
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None

        def build_req() -> urllib.request.Request:
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("x-api-key", self.token)
            req.add_header("Content-Type", "application/json")
            return req

        # ADV-1：429 带 Retry-After 时按提示等待后重试一次；无该头则不重试。
        for attempt in (0, 1):
            try:
                with urllib.request.urlopen(build_req(), timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt == 0:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    try:
                        wait = min(float(retry_after), 30.0) if retry_after is not None else None
                    except (TypeError, ValueError):
                        wait = None
                    if wait is not None:
                        time.sleep(wait)
                        continue
                    # 有 429 但没有可解析的 Retry-After：不盲目重试
                    raise PlaneError(
                        f"HTTP 429 {method} {path} :: 触发限流但未提供 Retry-After，请稍后重试",
                        status=429,
                    ) from None
                detail = exc.read().decode("utf-8", "replace")[:500]
                hint = ""
                if exc.code in (403, 404) and ("not valid" in detail or "permission" in detail.lower()):
                    hint = (
                        "token 可能已被软删除，或工作区 slug 漂移了（删除/重建工作区会让旧 token 失效）。"
                        "请重建 token 并核对 workspace_slug。"
                    )
                raise PlaneError(f"HTTP {exc.code} {method} {path} :: {detail}", status=exc.code, hint=hint) from None
            except urllib.error.URLError as exc:
                raise PlaneError(f"connection failed: {exc.reason}\nURL: {url}") from None

    def _paginate(self, path: str, params: Optional[dict] = None, limit: int = 500) -> list[dict]:
        """走 cursor 分页直到没有下一页或超过 limit 条。"""
        out: list[dict] = []
        cursor = None
        while True:
            p = {"per_page": 100}
            if params:
                p.update(params)
            if cursor:
                p["cursor"] = cursor
            data = self._call("GET", path, params=p)
            out.extend(data.get("results", []))
            cursor = data.get("next_cursor")
            if not data.get("next_page_results") or not cursor or len(out) >= limit:
                break
        return out

    # ---- identity ----

    def me(self) -> dict:
        return self._call("GET", "/api/v1/users/me/")

    # ---- projects ----

    def projects(self, project_ids: Optional[list[str]] = None) -> list[dict]:
        items = self._call("GET", f"/api/v1/workspaces/{self.slug}/projects/").get("results", [])
        wanted = set(project_ids or [])
        return [p for p in items if not wanted or p["id"] in wanted]

    # ---- states ----

    def states(self, project_id: str) -> list[dict]:
        data = self._call("GET", f"/api/v1/workspaces/{self.slug}/projects/{project_id}/states/")
        return data.get("results", [])

    # ---- labels ----

    def labels(self, project_id: str) -> list[dict]:
        data = self._call("GET", f"/api/v1/workspaces/{self.slug}/projects/{project_id}/labels/")
        return data.get("results", [])

    # ---- issues ----

    def issues(self, project_id: str) -> list[dict]:
        return self._paginate(
            f"/api/v1/workspaces/{self.slug}/projects/{project_id}/issues/", limit=500
        )

    def issue(self, project_id: str, issue_id: str) -> dict:
        return self._call(
            "GET", f"/api/v1/workspaces/{self.slug}/projects/{project_id}/issues/{issue_id}/"
        )

    def patch_issue(self, project_id: str, issue_id: str, body: dict) -> dict:
        return self._call(
            "PATCH",
            f"/api/v1/workspaces/{self.slug}/projects/{project_id}/issues/{issue_id}/",
            body=body,
        )

    # ---- comments ----

    def comments(self, project_id: str, issue_id: str) -> list[dict]:
        return self._paginate(
            f"/api/v1/workspaces/{self.slug}/projects/{project_id}/issues/{issue_id}/comments/",
            limit=200,
        )

    def add_comment(
        self, project_id: str, issue_id: str, html: str, parent: Optional[str] = None
    ) -> str:
        body: dict[str, Any] = {"comment_html": html}
        if parent:
            # 注意：v1 会丢弃 parent，故上层用「引用式回复」而非嵌套
            body["parent"] = parent
        data = self._call(
            "POST",
            f"/api/v1/workspaces/{self.slug}/projects/{project_id}/issues/{issue_id}/comments/",
            body=body,
        )
        return data["id"]

    def edit_comment(self, project_id: str, issue_id: str, comment_id: str, html: str) -> None:
        self._call(
            "PATCH",
            f"/api/v1/workspaces/{self.slug}/projects/{project_id}/issues/{issue_id}/comments/{comment_id}/",
            body={"comment_html": html},
        )

    def delete_comment(self, project_id: str, issue_id: str, comment_id: str) -> None:
        """删除一条评论（v1 comment detail 端点支持 DELETE）。"""
        self._call(
            "DELETE",
            f"/api/v1/workspaces/{self.slug}/projects/{project_id}/issues/{issue_id}/comments/{comment_id}/",
        )
