from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.db import get_db
from app.main import create_app

TEST_SECRET = "super-secret-internal-key-for-tests-123456"

SAMPLE_CATALOG = [
    {
        "folder": "001. ShiftMMS",
        "company_id": 1,
        "company_name": "Shiftsoft",
        "company_slug": "shift",
        "dart_version": "5.0.2",
        "dart_build": 3403,
        "android_ready": True,
        "android_app_id": "org.shiftsoft.mms",
        "android_version_name": "5.0.2",
        "android_version_code": 1051979,
        "android_build_num": 3403,
        "has_keystore": True,
        "has_google_services": True,
        "ios_ready": True,
        "ios_bundle_id": "org.shiftsoft.mms",
        "ios_version_name": "5.0.2",
        "ios_build_num": "3403",
        "ios_team_id": "25QMS26393",
        "has_ios_plist": True,
    },
    {
        "folder": "999. IncompleteClient",
        "company_id": 999,
        "company_name": "Incomplete",
        "company_slug": "incomplete",
        "dart_version": "1.0.0",
        "dart_build": 1,
        "android_ready": True,
        "android_app_id": "org.shiftsoft.incomplete",
        "android_version_name": "1.0.0",
        "android_version_code": 1,
        "android_build_num": 1,
        "has_keystore": True,
        "has_google_services": True,
        "ios_ready": False,
        "ios_bundle_id": "",
        "ios_version_name": "",
        "ios_build_num": "",
        "ios_team_id": "",
        "has_ios_plist": False,
    },
]


@pytest.fixture
def app_with_db(session_factory):
    app = create_app()

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    return app


def _test_settings(secret: str = TEST_SECRET) -> Settings:
    return Settings(
        debug=True,
        internal_api_secret=secret,
        app_url="https://osb.shiftsoft.org",
        flutter_branch="cherry/fcm-to-revamp",
        github_repo="Dinamigra/ss-flutter",
    )


@pytest.mark.asyncio
async def test_internal_api_secret_enforcement(app_with_db):
    # 1. Fail-closed when secret is not configured
    with patch("app.core.security.get_settings", return_value=_test_settings(secret="")):
        async with AsyncClient(
            transport=ASGITransport(app=app_with_db), base_url="http://test"
        ) as client:
            resp = await client.get(
                "/api/v1/flutter/clients", headers={"X-Internal-Secret": TEST_SECRET}
            )
            assert resp.status_code == 503

    # 2. Reject missing or wrong secret
    with patch("app.core.security.get_settings", return_value=_test_settings()):
        async with AsyncClient(
            transport=ASGITransport(app=app_with_db), base_url="http://test"
        ) as client:
            resp_missing = await client.get("/api/v1/flutter/clients")
            assert resp_missing.status_code == 401

            resp_wrong = await client.get(
                "/api/v1/flutter/clients", headers={"X-Internal-Secret": "wrong-secret"}
            )
            assert resp_wrong.status_code == 401


@pytest.mark.asyncio
async def test_list_clients_and_status_lookup(app_with_db):
    mock_play = {"configured": True, "found": True, "public_version": "5.0.1", "tracks": []}
    mock_asc = {"configured": True, "found": True, "app_id": "1441077896", "versions": [], "builds": []}

    with (
        patch("app.core.security.get_settings", return_value=_test_settings()),
        patch("app.routers.flutter.get_settings", return_value=_test_settings()),
        patch("app.services.flutter_service.load_static_catalog", return_value=SAMPLE_CATALOG),
        patch("app.services.flutter_service.query_google_play_live", return_value=mock_play) as play_fn,
        patch("app.services.flutter_service.query_app_store_live", return_value=mock_asc) as asc_fn,
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app_with_db), base_url="http://test"
        ) as client:
            headers = {"X-Internal-Secret": TEST_SECRET}

            # List all clients
            list_resp = await client.get("/api/v1/flutter/clients", headers=headers)
            assert list_resp.status_code == 200
            list_data = list_resp.json()
            assert list_data["branch"] == "cherry/fcm-to-revamp"
            assert len(list_data["clients"]) == 2

            # Lookup by numeric company_id with live store status
            status_resp = await client.get(
                "/api/v1/flutter/clients/1/status", headers=headers
            )
            assert status_resp.status_code == 200
            status_data = status_resp.json()
            assert status_data["client"]["folder"] == "001. ShiftMMS"
            assert status_data["google_play"]["public_version"] == "5.0.1"
            assert status_data["app_store"]["app_id"] == "1441077896"
            assert play_fn.call_count == 1
            assert asc_fn.call_count == 1

            # Lookup by company_slug with include_store_status=false (fast path)
            fast_resp = await client.get(
                "/api/v1/flutter/clients/shift/status?include_store_status=false",
                headers=headers,
            )
            assert fast_resp.status_code == 200
            assert fast_resp.json()["google_play"]["skipped"] is True
            assert play_fn.call_count == 1

            # Unknown identifier -> 404
            not_found = await client.get(
                "/api/v1/flutter/clients/nonexistent/status", headers=headers
            )
            assert not_found.status_code == 404


@pytest.mark.asyncio
async def test_trigger_conflict_poll_and_stop_lifecycle(app_with_db):
    mock_run = AsyncMock()

    with (
        patch("app.core.security.get_settings", return_value=_test_settings()),
        patch("app.routers.flutter.get_settings", return_value=_test_settings()),
        patch("app.services.flutter_service.load_static_catalog", return_value=SAMPLE_CATALOG),
        patch("app.services.flutter_service.run_flutter_trigger", mock_run),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app_with_db), base_url="http://test"
        ) as client:
            headers = {"X-Internal-Secret": TEST_SECRET}

            # Validation errors
            resp_empty = await client.post("/api/v1/flutter/trigger", json={}, headers=headers)
            assert resp_empty.status_code == 422

            resp_bad_ver = await client.post(
                "/api/v1/flutter/trigger",
                json={"company_id": 1, "version_name": "invalid-ver"},
                headers=headers,
            )
            assert resp_bad_ver.status_code == 422

            # Missing iOS config -> 400
            resp_not_ready = await client.post(
                "/api/v1/flutter/trigger",
                json={"company_id": 999, "platform": "ios"},
                headers=headers,
            )
            assert resp_not_ready.status_code == 400

            # Trigger iOS production build for company_id=1
            trig = await client.post(
                "/api/v1/flutter/trigger",
                json={
                    "company_id": 1,
                    "platform": "ios",
                    "action": "build_and_publish",
                    "track": "production",
                    "bump_version": True,
                    "version_name": "5.0.3",
                    "triggered_by": "henry@shiftsoft.org",
                    "source": "ss-revel",
                },
                headers=headers,
            )
            assert trig.status_code == 202
            trig_data = trig.json()
            exec_id = trig_data["execution_id"]
            assert trig_data["client"] == "001. ShiftMMS"
            assert trig_data["seravops_url"] == f"https://osb.shiftsoft.org/flutter/runs/{exec_id}"
            assert mock_run.await_count == 1
            _, kwargs = mock_run.await_args
            assert kwargs["skip_initial_meta_log"] is True
            assert kwargs["source"] == "ss-revel"
            assert kwargs["triggered_by"] == "henry@shiftsoft.org"

            # Overlapping platform (ios or both) while still pending -> 409 Conflict
            dup_ios = await client.post(
                "/api/v1/flutter/trigger",
                json={"company_id": 1, "platform": "ios"},
                headers=headers,
            )
            assert dup_ios.status_code == 409
            assert dup_ios.json()["detail"]["active_execution_id"] == exec_id

            dup_both = await client.post(
                "/api/v1/flutter/trigger",
                json={"company_id": 1, "platform": "both"},
                headers=headers,
            )
            assert dup_both.status_code == 409

            # Non-overlapping platform (android) while ios is running -> allowed (202)
            trig_android = await client.post(
                "/api/v1/flutter/trigger",
                json={"company_id": 1, "platform": "android", "action": "build_only"},
                headers=headers,
            )
            assert trig_android.status_code == 202

            # Poll execution detail
            detail = await client.get(
                f"/api/v1/flutter/executions/{exec_id}", headers=headers
            )
            assert detail.status_code == 200
            detail_data = detail.json()
            assert detail_data["execution_id"] == exec_id
            assert detail_data["pipeline"]["client"] == "001. ShiftMMS"
            assert detail_data["pipeline"]["source"] == "ss-revel"
            assert detail_data["pipeline"]["triggered_by"] == "henry@shiftsoft.org"
            assert len(detail_data["logs"]) >= 1

            # Stop the iOS execution
            stop_resp = await client.post(
                f"/api/v1/flutter/executions/{exec_id}/stop",
                json={"stopped_by": "ss-revel:henry"},
                headers=headers,
            )
            assert stop_resp.status_code == 200
            assert stop_resp.json()["ok"] is True

            # After stopping, triggering iOS again succeeds
            trig_again = await client.post(
                "/api/v1/flutter/trigger",
                json={"company_id": 1, "platform": "ios"},
                headers=headers,
            )
            assert trig_again.status_code == 202


@pytest.mark.asyncio
async def test_catalog_refresh_endpoint(app_with_db):
    with (
        patch("app.core.security.get_settings", return_value=_test_settings()),
        patch(
            "app.services.flutter_service.refresh_catalog_from_server2",
            new=AsyncMock(return_value=42),
        ),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app_with_db), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/api/v1/flutter/catalog/refresh",
                headers={"X-Internal-Secret": TEST_SECRET},
            )
            assert resp.status_code == 200
            assert resp.json() == {"ok": True, "count": 42}
