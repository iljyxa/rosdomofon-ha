"""Тесты для config_flow.py интеграции rosdomofon."""

from unittest.mock import Mock

import pytest
from homeassistant import config_entries, data_entry_flow
from homeassistant.core import HomeAssistant

from custom_components.rosdomofon import callback_auth, config_flow
from custom_components.rosdomofon.const import BASE_URL, DOMAIN, TOKEN_REQUEST_URL

pytestmark = pytest.mark.asyncio

_CALLBACK_API_URL = f"{BASE_URL}/abonents-service/api"
_CALLBACK_METHODS_URL = (
    f"{_CALLBACK_API_URL}/v1/abonents/79991234567/auth_available_methods"
    "?appName=rd_android&supportedMethods=callback%2Ccall%2Csms%2Ctelegram_or_sms%2Ctelegram"
)
_CALLBACK_CODE_URL = f"{_CALLBACK_API_URL}/v3/abonents/79991234567/auth_code"
_CALLBACK_STATUS_URL = (
    f"{_CALLBACK_API_URL}/v1/abonents/79991234567/auth_status?deliveryMethod=callback"
)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Делает custom_components/rosdomofon видимым для config flow в тестах."""
    yield


def _token_response(refresh_token="new_refresh_token", access_token="new_access_token"):
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_in": 3600,
        "token_type": "Bearer",
    }


async def _start_flow(hass: HomeAssistant):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


# --- Шаг выбора способа входа ---


async def test_user_step_shows_menu(hass: HomeAssistant):
    """Первый шаг предлагает все поддерживаемые способы входа."""
    result = await _start_flow(hass)

    assert result["type"] == data_entry_flow.FlowResultType.MENU
    assert result["step_id"] == "user"
    assert set(result["menu_options"]) == {"callback", "phone", "token"}


async def _start_callback(hass: HomeAssistant):
    result = await _start_flow(hass)
    flow_id = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "callback"}
    )
    assert result["step_id"] == "callback"
    return await hass.config_entries.flow.async_configure(
        flow_id, {"phone": "8 (999) 123-45-67"}
    )


def _mock_callback_offer(aioclient_mock):
    aioclient_mock.get(
        _CALLBACK_METHODS_URL, json=[{"deliveryMethod": "callback", "requestTimeout": 60}]
    )
    aioclient_mock.post(
        _CALLBACK_CODE_URL,
        json={
            "phone": "8 (800) 555-01-00",
            "secret": "temporary-secret",
            "triggeredMethod": "callback",
        },
    )


async def test_callback_exchanges_token_only_after_confirmation(hass: HomeAssistant, aioclient_mock):
    """Мастер показывает номер, а токен запрашивает только после подтверждения API."""
    _mock_callback_offer(aioclient_mock)
    aioclient_mock.get(_CALLBACK_STATUS_URL, json={"statusCode": 0})

    result = await _start_callback(hass)
    flow_id = result["flow_id"]
    assert result["step_id"] == "callback_confirm"
    assert result["description_placeholders"]["number"] == "+78005550100"
    assert "temporary-secret" not in repr(result)
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["errors"] == {"base": "callback_pending"}
    assert len(aioclient_mock.mock_calls) == 3

    aioclient_mock.clear_requests()
    aioclient_mock.get(_CALLBACK_STATUS_URL, json={"statusCode": 1})
    aioclient_mock.post(TOKEN_REQUEST_URL, json={**_token_response(), "expires_in": "3600"})
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"]["phone"] == "79991234567"
    assert result["data"]["token_data"]["expires_in"] == 3600
    assert result["data"]["token_data"]["refresh_token"] == "new_refresh_token"
    assert "timestamp" in result["data"]["token_data"]
    assert aioclient_mock.mock_calls[-1][2] == {
        "grant_type": "mobile_callback",
        "client_id": "abonent",
        "phone": "79991234567",
        "secret": "temporary-secret",
    }


async def test_callback_unavailable_for_phone(hass: HomeAssistant, aioclient_mock):
    """Мастер не запрашивает звонок у провайдера, предлагающего только SMS."""
    aioclient_mock.get(_CALLBACK_METHODS_URL, json=[{"deliveryMethod": "sms"}])

    result = await _start_callback(hass)

    assert result["step_id"] == "callback"
    assert result["errors"] == {"base": "callback_unavailable"}
    assert len(aioclient_mock.mock_calls) == 1


async def test_callback_expired_returns_to_phone_form(hass: HomeAssistant, aioclient_mock, monkeypatch):
    """После дедлайна мастер предлагает новый звонок без проверки старого."""
    clock = Mock()
    clock.monotonic.return_value = 100
    monkeypatch.setattr(callback_auth, "time", clock)
    monkeypatch.setattr(config_flow, "time", clock)
    _mock_callback_offer(aioclient_mock)
    result = await _start_callback(hass)
    flow_id = result["flow_id"]
    clock.monotonic.return_value = 160

    result = await hass.config_entries.flow.async_configure(flow_id, {})

    assert result["step_id"] == "callback"
    assert result["errors"] == {"base": "callback_expired"}
    assert result["data_schema"]({}) == {"phone": "79991234567"}
    assert len(aioclient_mock.mock_calls) == 2
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["step_id"] == "callback_confirm"
    assert len(aioclient_mock.mock_calls) == 4


async def test_callback_requires_refresh_token(hass: HomeAssistant, aioclient_mock):
    """Неполный ответ OAuth не создаёт запись интеграции."""
    _mock_callback_offer(aioclient_mock)
    aioclient_mock.get(_CALLBACK_STATUS_URL, json={"statusCode": 1})
    aioclient_mock.post(TOKEN_REQUEST_URL, json={"access_token": "access", "expires_in": 3600})

    result = await _start_callback(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["step_id"] == "callback"
    assert result["errors"] == {"base": "callback_token_failed"}


# --- Способ 1: номер телефона + SMS ---


async def test_phone_sms_flow_success(hass: HomeAssistant, aioclient_mock):
    """Полный успешный проход: номер -> SMS -> код -> запись создана."""
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/abonents-service/api/v1/abonents/79991234567/sms",
        status=200,
    )
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/authserver-service/oauth/token",
        json=_token_response(),
        status=200,
    )

    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "phone"}
    )
    assert result["step_id"] == "phone"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"phone": "+7 (999) 123-45-67"}
    )
    assert result["step_id"] == "sms"
    assert result["description_placeholders"]["phone"] == "79991234567"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"sms_code": "1234"}
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["title"] == "Росдомофон (79991234567)"
    assert result["data"]["phone"] == "79991234567"
    assert result["data"]["token_data"]["access_token"] == "new_access_token"
    assert "timestamp" in result["data"]["token_data"]


async def test_phone_step_invalid_length(hass: HomeAssistant, aioclient_mock):
    """Некорректная длина номера должна вернуть ошибку без запроса SMS."""
    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "phone"}
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"phone": "123"}
    )

    assert result["step_id"] == "phone"
    assert result["errors"]["phone"] == "invalid_phone_length"
    assert len(aioclient_mock.mock_calls) == 0


async def test_phone_step_sms_request_failed(hass: HomeAssistant, aioclient_mock):
    """Ошибка отправки SMS (не 200) должна вернуть base error."""
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/abonents-service/api/v1/abonents/79991234567/sms",
        status=500,
    )

    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "phone"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"phone": "79991234567"}
    )

    assert result["step_id"] == "phone"
    assert result["errors"]["base"] == "sms_failed"


async def test_sms_step_invalid_code(hass: HomeAssistant, aioclient_mock):
    """Неверный код должен вернуть ошибку invalid_code."""
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/abonents-service/api/v1/abonents/79991234567/sms",
        status=200,
    )
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/authserver-service/oauth/token",
        status=400,
    )

    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "phone"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"phone": "79991234567"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"sms_code": "0000"}
    )

    assert result["step_id"] == "sms"
    assert result["errors"]["base"] == "invalid_code"


# --- Способ 2: готовый refresh_token ---


async def test_token_step_success(hass: HomeAssistant, aioclient_mock):
    """Успешный обмен refresh_token на access_token создаёт запись без номера."""
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/authserver-service/oauth/token",
        json=_token_response(),
        status=200,
    )

    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "token"}
    )
    assert result["step_id"] == "token"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"refresh_token": "existing_refresh_token"}
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    # Номер телефона неизвестен — заголовок различает записи по хвосту токена.
    assert result["title"] == "Росдомофон (токен …oken)"
    assert result["data"]["phone"] is None
    assert result["data"]["token_data"]["access_token"] == "new_access_token"
    assert result["data"]["token_data"]["refresh_token"] == "new_refresh_token"
    assert "timestamp" in result["data"]["token_data"]

    # Запрос должен уйти именно с grant_type=refresh_token и переданным токеном
    call = aioclient_mock.mock_calls[0]
    sent_data = call[2]
    assert sent_data["grant_type"] == "refresh_token"
    assert sent_data["refresh_token"] == "existing_refresh_token"


async def test_token_step_response_without_new_refresh_token(hass: HomeAssistant, aioclient_mock):
    """Если сервер не вернул новый refresh_token, сохраняем введённый пользователем.

    OAuth2-сервер может не отдавать refresh_token в ответе, если он не
    изменился — без этой подстраховки TokenManager не смог бы обновлять
    access_token в дальнейшем (falls back on the submitted refresh_token).
    """
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/authserver-service/oauth/token",
        json={"access_token": "new_access_token", "expires_in": 3600},
        status=200,
    )

    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "token"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"refresh_token": "existing_refresh_token"}
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"]["token_data"]["refresh_token"] == "existing_refresh_token"


async def test_token_step_response_without_expires_in(hass: HomeAssistant, aioclient_mock):
    """Ответ 200 без expires_in считается ошибкой, а не пустым успехом.

    Без expires_in TokenManager._is_expired() упал бы с KeyError сразу
    при настройке записи.
    """
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/authserver-service/oauth/token",
        json={"access_token": "new_access_token", "refresh_token": "new_refresh_token"},
        status=200,
    )

    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "token"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"refresh_token": "some_token"}
    )

    assert result["step_id"] == "token"
    assert result["errors"]["base"] == "invalid_refresh_token"


async def test_token_step_response_without_access_token(hass: HomeAssistant, aioclient_mock):
    """Ответ 200 без access_token считается ошибкой, а не пустым успехом."""
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/authserver-service/oauth/token",
        json={},
        status=200,
    )

    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "token"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"refresh_token": "some_token"}
    )

    assert result["step_id"] == "token"
    assert result["errors"]["base"] == "invalid_refresh_token"


async def test_token_step_invalid_refresh_token(hass: HomeAssistant, aioclient_mock):
    """Ошибка обмена (например 401) должна вернуть invalid_refresh_token."""
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/authserver-service/oauth/token",
        status=401,
    )

    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "token"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"refresh_token": "bad_token"}
    )

    assert result["step_id"] == "token"
    assert result["errors"]["base"] == "invalid_refresh_token"


async def test_token_step_network_error(hass: HomeAssistant, aioclient_mock):
    """Сетевая ошибка при обмене токена не должна приводить к падению."""
    aioclient_mock.post(
        "https://rdba.rosdomofon.com/authserver-service/oauth/token",
        exc=TimeoutError,
    )

    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "token"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"refresh_token": "some_token"}
    )

    assert result["step_id"] == "token"
    assert result["errors"]["base"] == "invalid_refresh_token"
