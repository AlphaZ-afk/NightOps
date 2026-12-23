"""Read-only SonarQube Cloud issues client.

``SonarClient(token).fetch_findings(project_key)`` returns normalized dictionaries.
Pass an httpx transport for offline testing; callers should close the client or use
it as a context manager. Only the Cloud issues search endpoint is contacted.
"""
from __future__ import annotations

import re

import httpx


class SonarError(RuntimeError):
    """A sanitized Cloud transport, HTTP, or response-format failure."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class SonarClient:
    def __init__(self, token: str, *, timeout: float = 30.0,
                 transport: httpx.BaseTransport | None = None):
        if not isinstance(token, str) or not token.strip():
            raise ValueError("A SonarQube Cloud token is required")
        self._client = httpx.Client(
            base_url="https://sonarcloud.io", headers={"Authorization": f"Bearer {token}"},
            timeout=timeout, transport=transport, follow_redirects=False,
        )

    def close(self):
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def fetch_latest_analysis_revision(self, project_key: str, *, branch: str = 'main') -> str:
        if not isinstance(project_key, str) or not project_key.strip() or branch != 'main':
            raise ValueError('A trusted main project is required')
        try:
            response = self._client.get('/api/project_analyses/search', params={'project': project_key, 'branch': branch, 'ps': 1})
        except httpx.RequestError:
            raise SonarError('SonarQube Cloud analysis request failed') from None
        if not response.is_success:
            raise SonarError('SonarQube Cloud returned an HTTP error', status_code=response.status_code)
        try:
            analyses = response.json()['analyses']
            if not isinstance(analyses, list) or len(analyses) != 1:
                raise ValueError()
            revision = analyses[0]['revision']
            if not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{40}', revision):
                raise ValueError()
            return revision
        except (ValueError, KeyError, TypeError):
            raise SonarError('Invalid SonarQube analysis revision') from None

    def fetch_quality_gate(self, project_key: str, *, branch: str | None = None) -> dict:
        if not isinstance(project_key, str) or not project_key.strip():
            raise ValueError("project_key is required")
        params = {"projectKey": project_key}
        if branch is not None:
            if not isinstance(branch, str) or not branch.strip():
                raise ValueError("branch must be a nonempty string")
            params["branch"] = branch
        try:
            response = self._client.get("/api/qualitygates/project_status", params=params)
        except httpx.RequestError:
            raise SonarError("SonarQube Cloud request failed") from None
        if not response.is_success:
            raise SonarError("SonarQube Cloud returned an HTTP error", status_code=response.status_code)
        try:
            gate = response.json()["projectStatus"]
            if not isinstance(gate, dict) or gate.get("status") not in {"OK", "WARN", "ERROR", "NONE"}:
                raise ValueError
            if not isinstance(gate.get("conditions", []), list):
                raise ValueError
            return gate
        except (ValueError, TypeError, KeyError):
            raise SonarError("Invalid SonarQube Cloud response") from None

    def fetch_findings(self, project_key: str, *, branch: str | None = None,
                       page_size: int = 100) -> list[dict]:
        """Fetch all issues for a project, optionally restricted to a branch.

        Findings have key, rule, severity, type, status, message, component,
        file, line, and text_range fields. Missing optional fields are None.
        API or pagination failures raise SonarError rather than returning partial data.
        """
        if not isinstance(project_key, str) or not project_key.strip():
            raise ValueError("project_key is required")
        if branch is not None and (not isinstance(branch, str) or not branch.strip()):
            raise ValueError("branch must be a nonempty string")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 500:
            raise ValueError("page_size must be an integer between 1 and 500")
        params = {"componentKeys": project_key, "ps": page_size, "resolved": "false"}
        if branch is not None:
            params["branch"] = branch
        findings = []
        page = 1
        while True:
            params["p"] = page
            try:
                response = self._client.get("/api/issues/search", params=params)
            except httpx.RequestError:
                raise SonarError("SonarQube Cloud request failed") from None
            if not response.is_success:
                raise SonarError("SonarQube Cloud returned an HTTP error", status_code=response.status_code)
            try:
                payload = response.json()
                issues = payload["issues"]
                paging = payload["paging"]
                total = paging["total"]
                actual_page = paging["pageIndex"]
                actual_size = paging["pageSize"]
                if (not isinstance(issues, list) or not isinstance(total, int) or isinstance(total, bool)
                    or total < 0 or actual_page != page or actual_size != page_size
                    or len(issues) > page_size or not all(isinstance(i, dict) for i in issues)
                    or len(findings) + len(issues) > total):
                    raise ValueError
                for issue in issues:
                    if not isinstance(issue.get("key"), str) or not issue["key"]:
                        raise ValueError
                    component = issue.get("component")
                    path = component.split(":", 1)[1] if isinstance(component, str) and ":" in component else component
                    text_range = issue.get("textRange")
                    findings.append({
                        "key": issue["key"], "rule": issue.get("rule"),
                        "severity": issue.get("severity"), "type": issue.get("type"),
                        "status": issue.get("status"), "message": issue.get("message"),
                        "component": component, "file": path,
                        "line": issue.get("line", text_range.get("startLine") if isinstance(text_range, dict) else None),
                        "text_range": text_range,
                    })
                if len(findings) == total:
                    return findings
                if len(issues) != page_size:
                    raise ValueError
                page += 1
            except (ValueError, TypeError, KeyError):
                raise SonarError("Invalid SonarQube Cloud response") from None
