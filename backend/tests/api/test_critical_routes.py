from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator, Final

import httpx
import pytest
from dishka import AsyncContainer
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import AppConfig
from app.core.constants import API_V1, REFRESH_COOKIE_NAME
from app.core.db.uow import UnitOfWork
from app.core.enums import Locale, Role, SessionAudience
from app.core.security import create_access_token, hash_password, hash_refresh_token
from app.core.security.permissions import Permission
from app.modules.api_tokens.dto import CreateApiTokenDto
from app.modules.api_tokens.repository import ApiTokenRepository
from app.modules.auth.dto import CreateSessionDto
from app.modules.auth.repository import SessionRepository
from app.modules.users.dto import CreateUserDto, UserDto
from app.modules.users.repository import UserRepository
from tests.fakes.container import make_test_container

_PASSWORD: Final[str] = "Sup3rSecurePassword12345"
_SVG_LOGO: Final[bytes] = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256"></svg>'


@pytest.fixture
def app_config(config: AppConfig, tmp_path: Path) -> AppConfig:
    return config.model_copy(update={"media_dir": tmp_path})


@pytest.fixture
async def test_container(
    session: AsyncSession, app_config: AppConfig
) -> AsyncIterator[AsyncContainer]:
    # mirrors create_api_container() so every router below resolves its real usecase graph
    container = make_test_container(session, app_config)
    yield container
    await container.close()


@pytest.fixture
async def client(
    api_app: FastAPI, test_container: AsyncContainer
) -> AsyncIterator[httpx.AsyncClient]:
    api_app.state.dishka_container = test_container
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client


async def _create_user(
    user_repository: UserRepository, uow: UnitOfWork, config: AppConfig, role: Role, login: str
) -> UserDto:
    async with uow:
        user = await user_repository.create(
            CreateUserDto(
                login=login,
                password_hash=await hash_password(_PASSWORD, config.crypt_key.get_secret_value()),
                name=login,
                role=role,
                language=Locale.EN,
            )
        )
        await uow.commit()
    return user


async def _auth_headers(
    user: UserDto, session_repository: SessionRepository, config: AppConfig
) -> dict[str, str]:
    session = await session_repository.create(
        CreateSessionDto(
            user_id=user.id,
            refresh_token_hash=hash_refresh_token(f"refresh-{user.id}"),
            ip_address="127.0.0.1",
            user_agent=None,
            expires_at=datetime.now(timezone.utc) + timedelta(days=30),
            audience=SessionAudience.DASHBOARD,
        )
    )
    token = create_access_token(user.id, session.id, config.jwt_secret.get_secret_value())
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def owner_headers(
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
) -> dict[str, str]:
    owner = await _create_user(user_repository, uow, config, Role.OWNER, "critical-owner")
    return await _auth_headers(owner, session_repository, config)


@pytest.fixture
async def admin_headers(
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
) -> dict[str, str]:
    admin = await _create_user(user_repository, uow, config, Role.ADMIN, "critical-admin")
    return await _auth_headers(admin, session_repository, config)


async def test_status_allows_login_once_an_owner_exists(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    response = await client.get(f"{API_V1}/auth/status")

    assert response.status_code == 200
    body = response.json()
    assert body["is_login_allowed"] is True
    assert body["is_register_allowed"] is False


async def test_login_issues_access_token_and_httponly_refresh_cookie(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    response = await client.post(
        f"{API_V1}/auth/login", json={"login": "critical-owner", "password": _PASSWORD}
    )

    assert response.status_code == 200
    assert response.json()["access_token"]
    refresh_cookie = next(
        header
        for header in response.headers.get_list("set-cookie")
        if header.startswith(f"{REFRESH_COOKIE_NAME}=")
    )
    assert "httponly" in refresh_cookie.lower()


async def test_login_failure_does_not_reveal_whether_login_exists(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    wrong_password = await client.post(
        f"{API_V1}/auth/login", json={"login": "critical-owner", "password": "wrong"}
    )
    unknown_login = await client.post(
        f"{API_V1}/auth/login", json={"login": "nobody-here", "password": "wrong"}
    )

    assert wrong_password.status_code == unknown_login.status_code == 401
    assert wrong_password.json() == unknown_login.json()
    assert REFRESH_COOKIE_NAME not in wrong_password.cookies


async def test_oauth_authorize_rejects_unconfigured_provider(client: httpx.AsyncClient) -> None:
    response = await client.post(
        f"{API_V1}/auth/oauth/GITHUB/authorize", json={"audience": "dashboard"}
    )

    assert response.status_code == 400


async def test_oauth_callback_rejects_unknown_state(client: httpx.AsyncClient) -> None:
    response = await client.post(
        f"{API_V1}/auth/oauth/GITHUB/callback", json={"code": "code", "state": "forged"}
    )

    assert response.status_code == 401
    assert REFRESH_COOKIE_NAME not in response.cookies


async def test_passkey_options_rejected_while_passkeys_disabled(client: httpx.AsyncClient) -> None:
    response = await client.get(f"{API_V1}/auth/passkeys/authenticate/options")

    assert response.status_code == 400


async def test_passkey_verify_rejects_garbage_credential(client: httpx.AsyncClient) -> None:
    response = await client.post(
        f"{API_V1}/auth/passkeys/authenticate/verify", json={"credential": {"id": "x"}}
    )

    assert response.status_code == 401
    assert REFRESH_COOKIE_NAME not in response.cookies


async def test_public_appearance_needs_no_session(client: httpx.AsyncClient) -> None:
    response = await client.get(f"{API_V1}/appearance/dashboard")

    assert response.status_code == 200
    assert response.json()["has_logo"] is False


@pytest.mark.parametrize("target", ["dashboard", "cabinet"])
async def test_manifest_is_public(client: httpx.AsyncClient, target: str) -> None:
    response = await client.get(f"{API_V1}/appearance/{target}/manifest.webmanifest")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/manifest+json")
    assert response.headers["cache-control"] == "no-cache"
    assert response.json()["name"]


async def test_public_appearance_images_404_when_unset(client: httpx.AsyncClient) -> None:
    for target in ("dashboard", "cabinet"):
        for kind in ("logo", "favicon", "app-icon"):
            response = await client.get(f"{API_V1}/appearance/{target}/{kind}")
            assert response.status_code == 404
            assert response.json()["detail"] != "Not Found"  # usecase miss, not an unrouted path


async def test_public_logo_is_served_sandboxed(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    upload = await client.put(
        f"{API_V1}/settings/appearance/dashboard/images/logo",
        files={"file": ("logo.svg", _SVG_LOGO, "image/svg+xml")},
        headers=owner_headers,
    )
    assert upload.status_code == 200

    response = await client.get(f"{API_V1}/appearance/dashboard/logo")

    assert response.status_code == 200
    assert response.content == _SVG_LOGO
    assert "sandbox" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_cabinet_logo_is_separate_from_dashboard(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    upload = await client.put(
        f"{API_V1}/settings/appearance/cabinet/images/logo",
        files={"file": ("logo.svg", _SVG_LOGO, "image/svg+xml")},
        headers=owner_headers,
    )
    assert upload.status_code == 200
    assert upload.json()["has_logo"] is True

    cabinet = await client.get(f"{API_V1}/appearance/cabinet/logo")
    dashboard = await client.get(f"{API_V1}/appearance/dashboard")

    assert cabinet.content == _SVG_LOGO
    assert dashboard.json()["has_logo"] is False


async def test_tab_icon_redirects_to_the_default_when_unset(client: httpx.AsyncClient) -> None:
    for target in ("dashboard", "cabinet"):
        response = await client.get(f"{API_V1}/appearance/{target}/tab-icon")

        assert response.status_code == 307
        assert response.headers["location"] == "/favicon.svg"
        assert response.headers["cache-control"] == "no-cache"


async def test_tab_icon_serves_only_its_own_favicon(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    upload = await client.put(
        f"{API_V1}/settings/appearance/dashboard/images/favicon",
        files={"file": ("favicon.svg", _SVG_LOGO, "image/svg+xml")},
        headers=owner_headers,
    )
    assert upload.status_code == 200

    dashboard = await client.get(f"{API_V1}/appearance/dashboard/tab-icon")
    cabinet = await client.get(f"{API_V1}/appearance/cabinet/tab-icon")

    assert dashboard.status_code == 200
    assert dashboard.content == _SVG_LOGO
    assert dashboard.headers["cache-control"] == "no-cache"
    assert "sandbox" in dashboard.headers["content-security-policy"]
    assert cabinet.status_code == 307
    assert cabinet.headers["location"] == "/favicon.svg"


async def test_touch_icon_serves_the_app_icon_as_raster(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    icon = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"></svg>'
    upload = await client.put(
        f"{API_V1}/settings/appearance/cabinet/images/app_icon",
        files={"file": ("icon.svg", icon, "image/svg+xml")},
        headers=owner_headers,
    )
    assert upload.status_code == 200

    for method in ("GET", "HEAD"):
        response = await client.request(method, f"{API_V1}/appearance/cabinet/touch-icon")

        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.headers["cache-control"] == "no-cache"

    unset = await client.get(f"{API_V1}/appearance/dashboard/touch-icon")
    assert unset.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/banners/menu/ru",
        "/settings/appearance/dashboard/images/logo",
        "/settings/appearance/dashboard/images/favicon",
    ],
)
async def test_upload_is_not_parsed_before_auth(client: httpx.AsyncClient, path: str) -> None:
    # a malformed form answers 400 once parsed; without a session it must not get that far
    response = await client.put(
        f"{API_V1}{path}",
        content=b"--x\r\ngarbage",
        headers={"content-type": "multipart/form-data; boundary=x"},
    )

    assert response.status_code == 401


async def test_upload_without_a_file_part_is_refused(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    response = await client.put(
        f"{API_V1}/settings/appearance/dashboard/images/logo",
        files={"other": ("logo.svg", _SVG_LOGO, "image/svg+xml")},
        headers=owner_headers,
    )

    assert response.status_code == 400


@pytest.mark.parametrize("kind", ["thumbnails", "animations"])
async def test_emoji_media_404_for_unknown_id_without_session(
    client: httpx.AsyncClient, kind: str
) -> None:
    response = await client.get(f"{API_V1}/emoji-packs/{kind}/5368324170671202286")

    assert response.status_code == 404
    assert response.json()["detail"] != "Not Found"


async def test_promocode_activate_requires_session(client: httpx.AsyncClient) -> None:
    response = await client.post(f"{API_V1}/promocodes/activations", json={"code": "ANY"})

    assert response.status_code == 401


async def test_promocode_activate_rejects_api_token(
    client: httpx.AsyncClient, api_token_repository: ApiTokenRepository, uow: UnitOfWork
) -> None:
    # a token has no customer row behind it, so get_current_user refuses it
    secret = "critical-routes-token-secret"
    async with uow:
        await api_token_repository.create(
            CreateApiTokenDto(
                name="critical-routes",
                scopes=[Permission.PROMOCODES_VIEW.value],
                token_hash=hash_refresh_token(secret),
                created_by_user_id=None,
                expires_at=None,
            )
        )
        await uow.commit()

    response = await client.post(
        f"{API_V1}/promocodes/activations",
        json={"code": "ANY"},
        headers={"Authorization": f"Bearer {secret}"},
    )

    assert response.status_code == 403


async def test_promocode_activate_unknown_code_is_404(
    client: httpx.AsyncClient,
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
) -> None:
    customer = await _create_user(user_repository, uow, config, Role.USER, "critical-customer")
    headers = await _auth_headers(customer, session_repository, config)

    response = await client.post(
        f"{API_V1}/promocodes/activations", json={"code": "NO-SUCH-CODE"}, headers=headers
    )

    assert response.status_code == 404
    assert response.json()["detail"] != "Not Found"


async def test_bot_settings_never_return_the_token(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    token = "123456789:AAH-critical-routes-bot-token"
    update = await client.patch(
        f"{API_V1}/settings/bot",
        json={"token": token},
        headers=owner_headers,
    )
    read = await client.get(f"{API_V1}/settings/bot", headers=owner_headers)

    assert update.status_code == read.status_code == 200
    assert read.json()["is_configured"] is True
    for response in (update, read):
        assert token not in response.text
        assert "critical-webhook-secret" not in response.text


async def test_bot_proxy_never_comes_back_out(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    proxy_url = "socks5://proxy-user:proxy-pass@proxy.example:1080"
    put = await client.put(
        f"{API_V1}/settings/bot/proxy", json={"proxy_url": proxy_url}, headers=owner_headers
    )
    read = await client.get(f"{API_V1}/settings/bot", headers=owner_headers)
    delete = await client.delete(f"{API_V1}/settings/bot/proxy", headers=owner_headers)

    assert put.status_code == read.status_code == delete.status_code == 200
    assert read.json()["is_proxy_configured"] is True
    assert delete.json()["is_proxy_configured"] is False
    for response in (put, read):
        assert "proxy-pass" not in response.text


async def test_bot_settings_forbidden_for_customer(
    client: httpx.AsyncClient,
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
) -> None:
    customer = await _create_user(user_repository, uow, config, Role.USER, "critical-customer2")
    headers = await _auth_headers(customer, session_repository, config)

    response = await client.get(f"{API_V1}/settings/bot", headers=headers)

    assert response.status_code == 403


async def test_oauth_settings_never_return_client_secrets(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    secret = "critical-github-client-secret"
    update = await client.patch(
        f"{API_V1}/settings/oauth",
        json={"github_client_id": "critical-client-id", "github_client_secret": secret},
        headers=owner_headers,
    )
    read = await client.get(f"{API_V1}/settings/oauth", headers=owner_headers)

    assert update.status_code == read.status_code == 200
    assert read.json()["is_github_configured"] is True
    assert secret not in update.text
    assert secret not in read.text


async def test_gateway_settings_never_return_secret_fields(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    secret = "live_critical_routes_api_key"
    update = await client.put(
        f"{API_V1}/gateways/YOOKASSA/settings",
        json={"values": {"shop_id": "123456", "api_key": secret}},
        headers=owner_headers,
    )
    read = await client.get(f"{API_V1}/gateways", headers=owner_headers)

    assert update.status_code == read.status_code == 200
    assert secret not in update.text
    assert secret not in read.text


async def test_gateway_settings_forbidden_for_plain_admin(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
) -> None:
    response = await client.put(
        f"{API_V1}/gateways/YOOKASSA/settings",
        json={"values": {"shop_id": "123456", "api_key": "x"}},
        headers=admin_headers,
    )

    assert response.status_code == 403


async def test_gateway_min_amount_is_a_settings_field(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    url = f"{API_V1}/gateways/RIOPAY/settings"

    put = await client.put(url, json={"values": {"min_amount": "100"}}, headers=owner_headers)
    cleared = await client.put(url, json={"values": {"min_amount": ""}}, headers=owner_headers)

    assert put.status_code == 200
    assert put.json()["values"]["min_amount"] == "100"
    assert cleared.status_code == 200
    assert "min_amount" not in cleared.json()["values"]
    assert cleared.json()["defaults"] == {"min_amount": "1"}


async def test_gateways_carry_their_currency(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> None:
    url = f"{API_V1}/gateways"

    before = {
        g["type"]: g["currency"]
        for g in (await client.get(url, headers=owner_headers)).json()["items"]
    }
    put = await client.put(
        f"{url}/CRYPTOMUS/settings", json={"values": {"currency": "RUB"}}, headers=owner_headers
    )

    assert (before["YOOKASSA"], before["CRYPTOMUS"], before["TELEGRAM_STARS"]) == (
        "RUB",
        "USD",
        "XTR",
    )
    assert put.status_code == 200
    assert put.json()["currency"] == "RUB"


@pytest.mark.parametrize("amount", ["0", "1.5", "10000", "abc"])
async def test_gateway_min_amount_rejects_out_of_range(
    client: httpx.AsyncClient, owner_headers: dict[str, str], amount: str
) -> None:
    response = await client.put(
        f"{API_V1}/gateways/RIOPAY/settings",
        json={"values": {"min_amount": amount}},
        headers=owner_headers,
    )

    assert response.status_code == 400
    assert response.json()["code"] == "GATEWAY_MIN_AMOUNT_INVALID"


async def test_currency_rate_owner_only(
    client: httpx.AsyncClient, owner_headers: dict[str, str], admin_headers: dict[str, str]
) -> None:
    payload = {"rate": "90", "rounding_mode": "INTEGER"}

    admin_response = await client.put(
        f"{API_V1}/pricing/rates/RUB", json=payload, headers=admin_headers
    )
    owner_response = await client.put(
        f"{API_V1}/pricing/rates/RUB", json=payload, headers=owner_headers
    )

    assert admin_response.status_code == 403
    assert owner_response.status_code == 200


async def test_anchor_switch_forbidden_for_plain_admin(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
) -> None:
    response = await client.post(
        f"{API_V1}/pricing/actions/switch-anchor", json={"new_anchor": "RUB"}, headers=admin_headers
    )

    assert response.status_code == 403
