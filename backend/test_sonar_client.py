import httpx
import pytest

from backend.sonar_client import SonarClient, SonarError


def test_pagination_and_normalization():
    requests = []

    def handler(request):
        requests.append(request)
        page = int(request.url.params["p"])
        issue = {"key": f"i{page}", "component": "project:src/a.py", "rule": "py:1",
                 "severity": "MAJOR", "message": "message", "textRange": {"startLine": 7}}
        return httpx.Response(200, json={"issues": [issue], "paging": {
            "pageIndex": page, "pageSize": 1, "total": 2}})

    with SonarClient("secret", transport=httpx.MockTransport(handler)) as client:
        findings = client.fetch_findings("project", branch="feature/x", page_size=1)
    assert [x["key"] for x in findings] == ["i1", "i2"]
    assert findings[0]["file"] == "src/a.py"
    assert findings[0]["line"] == 7
    assert findings[0]["status"] is None
    assert all(r.url.host == "sonarcloud.io" and r.method == "GET" for r in requests)
    assert requests[0].headers["authorization"] == "Bearer secret"
    assert requests[0].url.params["branch"] == "feature/x"
    assert requests[0].url.params["componentKeys"] == "project"


def test_empty_results():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"issues": [],
        "paging": {"pageIndex": 1, "pageSize": 100, "total": 0}}))
    with SonarClient("token", transport=transport) as client:
        assert client.fetch_findings("p") == []


@pytest.mark.parametrize("status", [301, 401, 403, 429, 500])
def test_http_error_is_sanitized(status):
    transport = httpx.MockTransport(lambda request: httpx.Response(status, text="secret"))
    with SonarClient("secret", transport=transport) as client:
        with pytest.raises(SonarError) as error:
            client.fetch_findings("p")
    assert error.value.status_code == status
    assert "secret" not in str(error.value)


def test_network_error_is_sanitized():
    def handler(request):
        raise httpx.ConnectError("secret", request=request)
    with SonarClient("secret", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SonarError, match="request failed") as error:
            client.fetch_findings("p")
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"issues":[],"paging":{"pageIndex":1,"pageSize":100,"total":1}}',
                                 b'{"issues":[{}],"paging":{"pageIndex":1,"pageSize":100,"total":1}}'])
def test_invalid_response(body):
    with SonarClient("token", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))) as client:
        with pytest.raises(SonarError, match="Invalid"):
            client.fetch_findings("p")


def test_quality_gate_and_errors():
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"projectStatus": {"status": "ERROR", "conditions": []}})
    with SonarClient("token", transport=httpx.MockTransport(handler)) as client:
        assert client.fetch_quality_gate("project", branch="main")["status"] == "ERROR"
    assert seen[0].url.path == "/api/qualitygates/project_status"
    assert seen[0].url.params["branch"] == "main"
    with SonarClient("token", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))) as client:
        with pytest.raises(SonarError):
            client.fetch_quality_gate("project")


def test_validation():
    with pytest.raises(ValueError):
        SonarClient("")
    with SonarClient("token", transport=httpx.MockTransport(lambda r: pytest.fail("unexpected request"))) as client:
        for kwargs in ({"project_key": ""}, {"project_key": "p", "page_size": 501},
                       {"project_key": "p", "page_size": True}, {"project_key": "p", "branch": ""}):
            with pytest.raises(ValueError):
                client.fetch_findings(**kwargs)
