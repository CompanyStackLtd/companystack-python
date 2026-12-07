from __future__ import annotations

import asyncio
from typing import Any, Iterator, List

import pytest

from companystack import (
    APIConnectionError,
    AsyncCompanyStack,
    AuthenticationError,
    CompanyStack,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServerError,
)

from .mock_server import MockServer


@pytest.fixture(scope="module")
def api() -> Iterator[MockServer]:
    server = MockServer()
    yield server
    server.close()


def client(api: MockServer, key: str = "cs_test", **kw: Any) -> CompanyStack:
    return CompanyStack(key, base_url=api.url, max_retry_delay=0.05, **kw)


def last(api: MockServer) -> Any:
    return api.seen[-1]


def test_requests_send_key_and_parse_json(api: MockServer) -> None:
    with client(api) as cs:
        company = cs.get_company("00445790")
        assert company["company_name"] == "TESCO PLC"
        assert last(api)["headers"]["Authorization"] == "Bearer cs_test"
        assert last(api)["headers"]["User-Agent"].startswith("companystack-python/")
        cs.search_companies(q="tesco", postcode="AL7", limit=5)
        assert last(api)["path"] == "/company/search"
        assert last(api)["query"] == {"q": "tesco", "postcode": "AL7", "limit": "5"}
        assert cs.last_rate_limit["limit"] == 60


def test_path_segments_are_encoded(api: MockServer) -> None:
    client(api).get_psc_network("Jane Smith/Jones")
    assert last(api)["path"] == "/psc/network/Jane%20Smith%2FJones"


def test_post_bodies(api: MockServer) -> None:
    cs = client(api)
    r = cs.run_kyb_check({"company_number": "00445790", "reference": "client-1"})
    assert r["outcome"] == "pass"
    assert last(api)["method"] == "POST"
    assert last(api)["body"] == {"company_number": "00445790", "reference": "client-1"}
    added = cs.add_list_items(42, {"items": [{"company_number": "00445790", "tags": ["VIP"]}]})
    assert added["added"] == ["00445790"]


def test_text_responses_and_public_endpoints(api: MockServer) -> None:
    cs = client(api)
    assert cs.export_list_csv(42).startswith("company_number,company_name\n")
    cs.get_samples_index()
    assert "Authorization" not in last(api)["headers"]


def test_key_from_environment(api: MockServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMPANYSTACK_API_KEY", "cs_test")
    CompanyStack(base_url=api.url).get_company("00445790")
    assert last(api)["headers"]["Authorization"] == "Bearer cs_test"


def test_errors(api: MockServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COMPANYSTACK_API_KEY", raising=False)
    with pytest.raises(AuthenticationError):
        CompanyStack(base_url=api.url).get_company("00445790")
    with pytest.raises(NotFoundError) as nf:
        client(api).get_company("99999999")
    assert nf.value.status == 404
    with pytest.raises(PermissionDeniedError) as pd:
        client(api, "cs_free").get_health_score("00445790")
    assert pd.value.code == "plan_upgrade_required"
    assert pd.value.upgrade_url == "https://companystack.co.uk/pricing?product=api"
    with pytest.raises(APIConnectionError) as ce:
        CompanyStack("cs_test", base_url="http://127.0.0.1:9", max_retries=0).get_company("00445790")
    assert ce.value.status == 0


def test_retries_429_for_any_method(api: MockServer) -> None:
    api.fail_next(429, 1, "0")
    n = len(api.seen)
    assert client(api).run_kyb_check({"company_number": "00445790"})["outcome"] == "pass"
    assert len(api.seen) - n == 2


def test_rate_limit_error_after_retries(api: MockServer) -> None:
    api.fail_next(429, 5, "17")
    with pytest.raises(RateLimitError) as e:
        client(api, max_retries=1).get_company("00445790")
    assert e.value.retry_after == 17
    api.fail_next(200, 0)


def test_5xx_retried_on_get_not_post(api: MockServer) -> None:
    api.fail_next(503, 1)
    assert client(api).get_company("00445790")["company_number"] == "00445790"
    api.fail_next(503, 1)
    with pytest.raises(ServerError):
        client(api).run_kyb_check({"company_number": "00445790"})


def test_writes_carry_an_idempotency_key(api: MockServer) -> None:
    client(api).run_kyb_check({"company_number": "00445790"})
    first = api.seen[-1]["headers"].get("Idempotency-Key")
    assert first and len(first) == 36
    client(api).run_kyb_check({"company_number": "00445790"})
    assert api.seen[-1]["headers"].get("Idempotency-Key") != first
    client(api).get_company("00445790")
    assert "Idempotency-Key" not in api.seen[-1]["headers"]


def test_a_kept_write_is_asked_for_again_with_the_same_key(api: MockServer) -> None:
    api.fail_next(503, 1, "0", journaled=True)
    before = len(api.seen)
    assert client(api).run_kyb_check({"company_number": "00445790"})["outcome"] == "pass"
    sent = api.seen[before:]
    assert len(sent) == 2
    assert sent[0]["headers"]["Idempotency-Key"] == sent[1]["headers"]["Idempotency-Key"]
    api.fail_next(503, 5, "0", journaled=True)
    with pytest.raises(ServerError) as e:
        client(api).run_kyb_check({"company_number": "00445790"})
    assert e.value.journaled is True
    assert e.value.idempotency_key == api.seen[-1]["headers"]["Idempotency-Key"]
    api.fail_next(200, 0)


def test_offset_pagination(api: MockServer) -> None:
    n = len(api.seen)
    names = [c["company_name"] for c in client(api).iter_search_companies(q="example", limit=10)]
    assert len(names) == 25
    assert [s["query"].get("offset") for s in api.seen[n:]] == ["0", "10", "20"]
    assert len(list(client(api, "cs_free").iter_search_companies(q="example"))) == 10
    assert len(list(client(api).iter_search_companies(q="example", limit=10, max_items=12))) == 12


def test_cursor_pagination(api: MockServer) -> None:
    ids = [e["id"] for e in client(api).iter_list_changes(limit=3)]
    assert ids == [f"chg_{i}" for i in range(1, 8)]


def test_async_client(api: MockServer) -> None:
    async def main() -> List[str]:
        async with AsyncCompanyStack("cs_test", base_url=api.url, max_retry_delay=0.05) as cs:
            company = await cs.get_company("00445790")
            assert company["company_name"] == "TESCO PLC"
            api.fail_next(503, 1)
            assert (await cs.get_company("00445790"))["company_number"] == "00445790"
            with pytest.raises(PermissionDeniedError):
                async with AsyncCompanyStack("cs_free", base_url=api.url) as free:
                    await free.get_health_score("00445790")
            return [e["id"] async for e in cs.iter_list_changes(limit=3)]

    assert asyncio.run(main()) == [f"chg_{i}" for i in range(1, 8)]


def test_error_carries_the_upgrade_object() -> None:
    upgrade = {
        "recommendation": "plan",
        "minimum_plan": {"code": "starter", "name": "API Starter", "checkout_url": "https://companystack.co.uk/checkout?product=api&plan=starter&interval=monthly"},
        "contact_url": None,
        "message": "sample",
    }
    err = RateLimitError("Daily request limit exceeded", status=429, body={"code": "rate_limited", "upgrade": upgrade})
    assert err.upgrade is not None
    assert err.upgrade["minimum_plan"]["code"] == "starter"
    # No upgrade object, or an endpoint's own partial-answer block in another form: None
    assert RateLimitError("x", status=429, body={"code": "rate_limited"}).upgrade is None
    assert PermissionDeniedError("x", status=403, body={"upgrade": {"message": "m", "upgrade_url": "u"}}).upgrade is None
