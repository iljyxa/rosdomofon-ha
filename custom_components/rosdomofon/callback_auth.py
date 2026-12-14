"""Подтверждение входа исходящим звонком на номер Росдомофона."""

import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode

import aiohttp

from .const import AUTH_CODE_URL, AUTH_METHODS_URL, AUTH_STATUS_URL

_APP_NAME = "rd_android"
_METHODS = ("callback", "call", "sms", "telegram_or_sms", "telegram")
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)


class CallbackAuthError(Exception):
    """Ошибка с ключом для перевода в мастере настройки."""


@dataclass(frozen=True)
class CallbackChallenge:
    """Номер для звонка и временные данные для обмена на OAuth-токен."""

    number: str
    deadline: float
    secret: str = field(repr=False)


async def _request_json(session: aiohttp.ClientSession, method: str, url: str, **kwargs):
    try:
        async with session.request(
            method, url, timeout=_REQUEST_TIMEOUT, allow_redirects=False, **kwargs
        ) as response:
            if response.status == 429:
                raise CallbackAuthError("callback_rate_limited")
            if response.status != 200:
                raise CallbackAuthError("callback_service_error")
            return await response.json(content_type=None)
    except (aiohttp.ClientConnectionError, TimeoutError):
        raise CallbackAuthError("cannot_connect") from None
    except (aiohttp.ClientError, ValueError):
        raise CallbackAuthError("callback_service_error") from None


async def request_callback(session: aiohttp.ClientSession, phone: str) -> CallbackChallenge:
    """Проверяет доступность способа входа и запрашивает номер для звонка."""
    query = urlencode({"appName": _APP_NAME, "supportedMethods": ",".join(_METHODS)})
    methods = await _request_json(session, "GET", f"{AUTH_METHODS_URL.format(phone=phone)}?{query}")
    if not isinstance(methods, list):
        raise CallbackAuthError("callback_service_error")
    callback = next(
        (
            method
            for method in methods
            if isinstance(method, dict) and method.get("deliveryMethod") == "callback"
        ),
        None,
    )
    if callback is None:
        raise CallbackAuthError("callback_unavailable")

    try:
        duration = int(callback.get("requestTimeout", 60))
    except (TypeError, ValueError, OverflowError):
        raise CallbackAuthError("callback_service_error") from None
    if duration <= 0:
        raise CallbackAuthError("callback_service_error")

    deadline = time.monotonic() + min(duration, 180)
    result = await _request_json(
        session,
        "POST",
        AUTH_CODE_URL.format(phone=phone),
        json={"appName": _APP_NAME, "deliveryMethod": "callback", "supportedMethods": _METHODS},
    )
    if not isinstance(result, dict) or result.get("triggeredMethod") not in (None, "callback"):
        raise CallbackAuthError("callback_service_error")

    raw_number, secret = result.get("phone"), result.get("secret")
    if not isinstance(raw_number, str) or not re.fullmatch(r"\+?[0-9 ()-]{5,30}", raw_number):
        raise CallbackAuthError("callback_service_error")
    digits = re.sub(r"\D", "", raw_number)
    if not 10 <= len(digits) <= 15 or not isinstance(secret, str) or not secret.strip():
        raise CallbackAuthError("callback_service_error")
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    return CallbackChallenge(number=f"+{digits}", deadline=deadline, secret=secret)


async def callback_confirmed(session: aiohttp.ClientSession, phone: str) -> bool:
    """Проверяет, зарегистрировал ли сервис исходящий звонок абонента."""
    url = f"{AUTH_STATUS_URL.format(phone=phone)}?deliveryMethod=callback"
    result = await _request_json(session, "GET", url)
    if not isinstance(result, dict) or type(result.get("statusCode")) is not int:
        raise CallbackAuthError("callback_service_error")
    return result["statusCode"] == 1
