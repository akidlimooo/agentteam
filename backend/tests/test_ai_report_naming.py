"""v2.9：AI 报告名称（实例名_生成时间）与同秒去重。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.api.ai import _base_display_name
from app.services.report_naming import format_report_name, sanitize_instance_name

pytestmark = pytest.mark.asyncio

CREATED = datetime(2026, 12, 11, 9, 55, 10, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("BI", "BI"),
        ("BI 系统", "BI_系统"),
        ("BI/核心:库", "BI_核心_库"),
        ("  BI__01  ", "BI_01"),
        ("BI-01", "BI-01"),
        ("", "DB"),
        ("///", "DB"),
    ],
)
def test_sanitize_instance_name(raw: str, expected: str) -> None:
    assert sanitize_instance_name(raw) == expected


def test_format_report_name() -> None:
    expected = CREATED.astimezone().strftime("%Y%m%d%H%M%S")
    assert format_report_name("BI 系统", CREATED) == f"BI_系统_{expected}"


async def _create_instance(pool, name: str) -> int:
    return await pool.fetchval(
        "INSERT INTO instances (name, db_type, host, port, username, password_enc) "
        "VALUES ($1, 'postgresql', '127.0.0.1', 5432, 'u', 'x') RETURNING id",
        name,
    )


async def _create_report(pool, instance_id: int, name: str, created: datetime, kind: str = "diagnosis") -> int:
    return await pool.fetchval(
        "INSERT INTO ai_reports "
        "(instance_id, instance_name, start_ts, end_ts, status, kind, created_at) "
        "VALUES ($1, $2, now() - interval '1 hour', now(), 'done', $3, $4) RETURNING id",
        instance_id,
        name,
        kind,
        created,
    )


async def test_list_names_and_dedup(client, auth_headers) -> None:
    db = client.app.state.storage.pool
    bi = await _create_instance(db, "BI 系统")
    other = await _create_instance(db, "CRM")
    first = await _create_report(db, bi, "BI 系统", CREATED)
    second = await _create_report(db, bi, "BI 系统", CREATED)
    third = await _create_report(db, bi, "BI 系统", CREATED, kind="log_analysis")
    other_id = await _create_report(db, other, "CRM", CREATED)

    response = await client.get("/api/ai/reports", headers=auth_headers)
    assert response.status_code == 200, response.text
    names = {item["id"]: item["display_name"] for item in response.json()}

    base = format_report_name("BI 系统", CREATED)
    assert names[first] == base
    assert names[second] == f"{base}_2"
    assert names[third] == f"{base}_3"
    assert names[other_id] == format_report_name("CRM", CREATED)


async def test_detail_name_matches_list(client, auth_headers) -> None:
    db = client.app.state.storage.pool
    bi = await _create_instance(db, "BI")
    first = await _create_report(db, bi, "BI", CREATED)
    second = await _create_report(db, bi, "BI", CREATED)

    await client.get("/api/ai/reports", headers=auth_headers)
    response = await client.get(f"/api/ai/reports/{second}", headers=auth_headers)
    assert response.status_code == 200, response.text
    base = format_report_name("BI", CREATED)
    assert response.json()["display_name"] == f"{base}_2"

    first_response = await client.get(f"/api/ai/reports/{first}", headers=auth_headers)
    assert first_response.json()["display_name"] == base


async def test_fallback_when_created_at_missing() -> None:
    assert _base_display_name({"id": 5, "instance_name": "BI 系统"}) == "BI_系统_报告5"
