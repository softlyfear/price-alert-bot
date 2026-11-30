from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import signal
import subprocess
import sys
import traceback
from collections.abc import AsyncIterator
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Coroutine
from inspect import CORO_CLOSED
from inspect import getcoroutinestate
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from typing import Any
from typing import NamedTuple
from typing import cast
from zoneinfo import ZoneInfo

import aiohttp
import httpx
import pytest
from aiogram import Bot
from aiogram import Dispatcher
from aiogram import Router
from aiogram.exceptions import TelegramNetworkError
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.fsm.storage.base import BaseEventIsolation
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.methods import GetMe
from aiogram.methods import GetUpdates
from aiogram.methods import SetMyCommands
from aiogram.methods import SetMyDescription
from aiogram.methods import SetMyShortDescription
from aiogram.methods import TelegramMethod
from aiogram.types import InlineKeyboardMarkup
from aiogram.types import Message as TgMessage
from aiogram.types import Update
from multidict import CIMultiDict
from multidict import CIMultiDictProxy
from pydantic import SecretStr
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker
from yarl import URL

from app import main
from app.bot.keyboards import notice_keyboard
from app.bot.setup import _INFLIGHT_KEY
from app.bot.setup import InFlightUpdatesTracker
from app.bot.setup import create_dispatcher
from app.bot.setup import wait_for_inflight_updates
from app.core.config import AppSettings
from app.core.config import BotSecret
from app.core.config import DatabaseSettings
from app.core.config import OzonSettings
from app.core.config import RedisSettings
from app.core.config import Settings
from app.core.config import WbSettings
from app.core.logging import setup_logging
from app.models.enums import Marketplace
from app.repositories.alert import AlertRepository
from app.repositories.product import ProductRepository
from app.repositories.user import UserRepository
from app.schemas.marketplace import FetchFailureReason
from app.schemas.marketplace import MarketplaceFetchFailure
from app.services.notification import NotificationService
from app.services.ozon_access import BrowserOzonAccessProvider
from app.services.ozon_access import OzonAccess
from app.services.ozon_client import OzonReply
from app.services.ozon_client import OzonSession
from app.services.price_service import REFRESH_DEADLINE_SECONDS
from app.services.price_service import PriceRefresher
from app.services.price_service import RefreshLimiter
from app.services.price_service import RefreshThrottled
from app.services.socks_relay import SocksProxy
from app.services.wb_access import BrowserWbAccessProvider
from app.services.wb_access import WbAccessStage
from app.services.wb_access import WbAccessUnavailable
from tests.unit.conftest import FAKE_BOT_USER
from tests.unit.conftest import build_fake_bot
from tests.unit.conftest import make_command_update
from tests.unit.ozon_stubs import FakeOzonSession
from tests.unit.ozon_stubs import StubOzonAccess
from tests.unit.ozon_stubs import make_access
from tests.unit.wb_access_stub import StubWbAccess
from tests.unit.wb_access_stub import stub_client_factory

if TYPE_CHECKING:
    from loguru import Message
    from loguru import Record

_REPO_ROOT = Path(__file__).resolve().parents[2]

_SETTINGS_PREFIX_MODELS = (
    ("DB__", DatabaseSettings),
    ("TG__", BotSecret),
    ("REDIS__", RedisSettings),
    ("APP__", AppSettings),
    ("WB__", WbSettings),
    ("OZON__", OzonSettings),
)


def _delenv_settings_prefix_space(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear every ``DB__``/``TG__``/``REDIS__``/``APP__`` variable
    ``get_settings()`` could read (convention 19), not just the ones a test
    sets itself -- see ``tests/unit/core/test_config.py`` for the measured
    failure mode this guards against.
    """
    for prefix, model in _SETTINGS_PREFIX_MODELS:
        for field_name in model.model_fields:
            monkeypatch.delenv(f"{prefix}{field_name}", raising=False)


# --- AC5: honest startup failure -----------------------------------------


@pytest.mark.asyncio
async def test_lifespan_fails_honestly_on_invalid_db_port_and_missing_bot_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_password_marker = "db-password-marker-XYZ"
    redis_password_marker = "redis-password-marker-XYZ"

    _delenv_settings_prefix_space(monkeypatch)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    main.get_settings.cache_clear()  # type: ignore[attr-defined]

    monkeypatch.setenv("DB__USER", "db_user")
    monkeypatch.setenv("DB__PASSWORD", db_password_marker)
    monkeypatch.setenv("DB__HOST", "db-host")
    monkeypatch.setenv("DB__BUSY_TIMEOUT_SECONDS", "not-a-number")  # invalid: AC5
    monkeypatch.setenv("DB__NAME", "pricebot")
    monkeypatch.setenv("DB__ECHO", "false")
    monkeypatch.setenv("DB__POOL_SIZE", "5")
    monkeypatch.setenv("DB__MAX_OVERFLOW", "10")
    monkeypatch.setenv("DB__POOL_PRE_PING", "true")
    monkeypatch.setenv("DB__POOL_RECYCLE", "1800")
    monkeypatch.setenv("DB__AUTOFLUSH", "false")
    monkeypatch.setenv("DB__EXPIRE_ON_COMMIT", "false")
    # TG__BOT_TOKEN deliberately left unset: AC5
    monkeypatch.setenv("REDIS__HOST", "redis-host")
    monkeypatch.setenv("REDIS__PASSWORD", redis_password_marker)

    # Positive control: the markers really are in the environment this
    # settings construction will read.
    import os

    assert os.environ["DB__PASSWORD"] == db_password_marker
    assert os.environ["REDIS__PASSWORD"] == redis_password_marker

    try:
        with pytest.raises(ValidationError) as exc_info:
            async with main.lifespan(main.app):
                pytest.fail("lifespan must not yield on invalid settings")
    finally:
        main.get_settings.cache_clear()  # type: ignore[attr-defined]

    text = str(exc_info.value)
    assert db_password_marker not in text
    assert redis_password_marker not in text


@pytest.mark.asyncio
async def test_lifespan_fails_honestly_when_redis_is_unreachable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real ``create_storage()`` runs (so the real password-extraction code
    path is exercised); only the network call inside it is intercepted, by
    monkeypatching ``redis.asyncio.Redis.ping`` to fail without opening a
    socket. Also asserts the failed startup closes the storage once.
    """
    from redis.asyncio import Redis

    redis_password_marker = "redis-password-marker-unreachable"

    async def failing_ping(self: Redis) -> bool:
        raise ConnectionError("simulated: redis unreachable")

    monkeypatch.setattr(Redis, "ping", failing_ping)

    close_calls: list[None] = []
    real_close = RedisStorage.close

    async def spying_close(self: RedisStorage) -> None:
        close_calls.append(None)
        await real_close(self)

    monkeypatch.setattr(RedisStorage, "close", spying_close)

    settings = _make_orchestration_settings(redis_password=redis_password_marker)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "get_engine", lambda: None)

    assert settings.redis.PASSWORD is not None
    assert settings.redis.PASSWORD.get_secret_value() == redis_password_marker

    with pytest.raises(RuntimeError, match="Redis is not reachable"):
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when Redis is unreachable")

    err = capsys.readouterr().err
    assert redis_password_marker not in err
    assert len(close_calls) == 1


# --- AC9: import isolation -------------------------------------------------


def test_importing_app_main_in_empty_environment_builds_nothing() -> None:
    """``import app.main`` must succeed with rc=0 and no environment at all:
    settings are read and the ``Bot`` is built only inside ``lifespan()``.
    """
    check_script = (
        "import importlib\n"
        "config = importlib.import_module('app.core.config')\n"
        "config.Settings.model_config['env_file'] = None\n"
        "main = importlib.import_module('app.main')\n"
        "assert hasattr(main, 'app'), 'FastAPI app not built'\n"
        "print('OK')\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", check_script],
        capture_output=True,
        text=True,
        check=False,
        cwd=_REPO_ROOT,
        env={},
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"


# --- Shared doubles for the orchestration-level tests (AC4(c), AC6, AC7) --


class _FakeRedisClient:
    """Stand-in for ``redis.asyncio.Redis``: no socket, ``ping``/``aclose``."""

    def __init__(self, *, ping_raises: Exception | None = None) -> None:
        self._ping_raises = ping_raises
        self.ping_calls = 0
        self.aclose_calls = 0

    async def ping(self) -> bool:
        self.ping_calls += 1
        if self._ping_raises is not None:
            raise self._ping_raises
        return True

    async def aclose(self, close_connection_pool: bool = True) -> None:
        self.aclose_calls += 1


def _make_orchestration_settings(
    *,
    bot_token: str = "1:orchestration-token",
    redis_password: str | None = None,
    pool_size: int = 1,
    max_overflow: int = 1,
    concurrency: int = 3,
    ozon_proxy_url: str | None = None,
) -> Settings:
    """Settings with non-default HTTP timeout, product limit (PAB-068),
    scheduler interval, cooldown and concurrency (PAB-069)."""
    return Settings(
        _env_file=None,
        db=DatabaseSettings(PATH=Path("test-database.sqlite3")),
        tg=BotSecret(BOT_TOKEN=SecretStr(bot_token)),
        redis=RedisSettings(
            HOST="redis-host",
            PASSWORD=SecretStr(redis_password) if redis_password is not None else None,
        ),
        app=AppSettings(
            HTTP_TIMEOUT_SECONDS=7.5,
            MAX_PRODUCTS_PER_USER=13,
            SCHEDULER_INTERVAL_SECONDS=777,
            ALERT_COOLDOWN_SECONDS=4321,
            MARKETPLACE_CONCURRENCY=concurrency,
        ),
        wb=WbSettings(
            TOKEN_TIMEOUT_SECONDS=11.0,
            FAILURE_PAUSE_SECONDS=222.0,
            LAUNCH_BUDGET=4,
            LAUNCH_WINDOW_SECONDS=333.0,
            BROWSER_SANDBOX=True,
        ),
        ozon=OzonSettings(
            TOKEN_TIMEOUT_SECONDS=12.0,
            FAILURE_PAUSE_SECONDS=234.0,
            LAUNCH_BUDGET=5,
            LAUNCH_WINDOW_SECONDS=345.0,
            BROWSER_SANDBOX=True,
            PROXY_URL=SecretStr(ozon_proxy_url) if ozon_proxy_url else None,
        ),
    )


_SESSION_FACTORY = async_sessionmaker(class_=AsyncSession)

StartPolling = (
    Any  # Callable[..., Awaitable[None]], kept loose: aiogram's own signature
)


def _controlled_polling() -> tuple[StartPolling, StartPolling]:
    """The polling double stops only when requested, avoiding a shutdown deadlock."""
    stop_event = asyncio.Event()

    async def start_polling(*args: Any, **kwargs: Any) -> None:
        await stop_event.wait()

    async def stop_polling(*args: Any, **kwargs: Any) -> None:
        stop_event.set()

    return start_polling, stop_polling


def _build_bare_dispatcher(
    storage: RedisStorage,
    *,
    start_polling: StartPolling | None = None,
    stop_polling: StartPolling | None = None,
) -> Dispatcher:
    """Use controlled polling to avoid a busy loop against the fake session."""
    dispatcher = Dispatcher(storage=storage)
    tracker = InFlightUpdatesTracker()
    dispatcher.update.outer_middleware(tracker)
    dispatcher[_INFLIGHT_KEY] = tracker
    if start_polling is not None:
        dispatcher.start_polling = start_polling  # type: ignore[method-assign]
    if stop_polling is not None:
        dispatcher.stop_polling = stop_polling  # type: ignore[method-assign]
    return dispatcher


def _patch_orchestration_factories(
    monkeypatch: pytest.MonkeyPatch,
    *,
    bot: Bot,
    start_polling: StartPolling | None = None,
    stop_polling: StartPolling | None = None,
    get_engine_calls: list[None] | None = None,
    redis_client: _FakeRedisClient | None = None,
    dispatcher_calls: list[tuple[Any, ...]] | None = None,
    settings: Settings | None = None,
    scheduler_loop: StartPolling | None = None,
    loop_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] | None = None,
) -> RedisStorage:
    """Keep unrelated tests from racing a real scheduler pass."""
    settings = settings or _make_orchestration_settings()
    created = dispatcher_calls if dispatcher_calls is not None else []
    storage = RedisStorage(redis=cast(Any, redis_client or _FakeRedisClient()))
    calls = get_engine_calls if get_engine_calls is not None else []

    def fake_get_engine() -> object:
        calls.append(None)
        return object()

    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "get_engine", fake_get_engine)
    monkeypatch.setattr(main, "create_storage", lambda _settings: storage)
    monkeypatch.setattr(main, "create_bot", lambda _settings: bot)
    monkeypatch.setattr(main, "get_sessionmaker", lambda: _SESSION_FACTORY)

    def fake_create_dispatcher(_storage: Any, *rest: Any) -> Dispatcher:
        created.append((_storage, *rest))
        return _build_bare_dispatcher(
            _storage, start_polling=start_polling, stop_polling=stop_polling
        )

    monkeypatch.setattr(main, "create_dispatcher", fake_create_dispatcher)

    async def idle_loop(*args: Any, **kwargs: Any) -> None:
        if loop_calls is not None:
            loop_calls.append((args, kwargs))
        await kwargs["stop_event"].wait()

    monkeypatch.setattr(main, "price_check_loop", scheduler_loop or idle_loop)
    return storage


# --- AC6: /health ------------------------------------------------------


async def _finish_immediately(*args: Any, **kwargs: Any) -> None:
    return None


@pytest.mark.asyncio
async def test_health_returns_200_while_polling_task_is_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drive lifespan directly to keep startup and shutdown on the same event loop."""
    get_engine_calls: list[None] = []
    bot = build_fake_bot()
    start_polling, stop_polling = _controlled_polling()
    storage = _patch_orchestration_factories(
        monkeypatch,
        bot=bot,
        start_polling=start_polling,
        stop_polling=stop_polling,
        get_engine_calls=get_engine_calls,
    )

    async with main.lifespan(main.app):
        calls_before_health = len(get_engine_calls)
        redis_client = cast(_FakeRedisClient, storage.redis)
        ping_calls_before = redis_client.ping_calls
        session_requests_before = len(bot.session.requests)  # type: ignore[attr-defined]

        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.get("/health")

        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

        # AC6: no DB/Redis/network calls made to serve /health itself.
        assert len(get_engine_calls) == calls_before_health
        assert redis_client.ping_calls == ping_calls_before
        assert len(bot.session.requests) == session_requests_before  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_health_returns_503_after_polling_task_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = build_fake_bot()
    _patch_orchestration_factories(
        monkeypatch, bot=bot, start_polling=_finish_immediately
    )

    async with main.lifespan(main.app):
        await main.app.state.polling_task  # deterministic: wait for it to finish

        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.get("/health")

        assert response.status_code == 503
        assert response.json() == {"status": "polling stopped"}


# --- AC4(c): a session answering every call with 401 leaks no secret ------


@pytest.mark.asyncio
async def test_startup_against_a_401_bot_session_does_not_leak_the_token_to_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Capture both loguru and stdlib logging; pytest intercepts the latter before
    stderr.
    """
    import logging

    token_marker = "1:unauthorized-token-marker"
    redis_password_marker = "redis-pw-marker-401-test"

    async def unauthorized_responder(method: TelegramMethod[Any]) -> Any:
        raise TelegramUnauthorizedError(method=method, message="Unauthorized")

    bot = build_fake_bot(
        token=token_marker, responder=unauthorized_responder, preset_me=False
    )
    _patch_orchestration_factories(monkeypatch, bot=bot)
    settings = _make_orchestration_settings(
        bot_token=token_marker, redis_password=redis_password_marker
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)

    assert bot.token == token_marker  # positive control

    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(RuntimeError, match=_STARTUP_FAILURE_PREFIX),
    ):
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when getMe is rejected")

    # Positive control: the request really went out against the fake session.
    assert len(bot.session.requests) > 0  # type: ignore[attr-defined]

    err = capsys.readouterr().err
    # Positive control of the loguru channel: the startup ERROR is on stderr.
    assert "Telegram is not available at startup" in err
    assert token_marker not in err
    assert redis_password_marker not in err
    assert token_marker not in caplog.text
    assert redis_password_marker not in caplog.text

    # Positive control: caplog really does capture the standard `logging`
    # channel the assertions above rely on -- without this, an absent
    # marker there would be meaningless if the channel were silently
    # dropped instead of genuinely empty.
    canary_marker = "logging-channel-canary-401-test"
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("aiogram").error("canary: %s", canary_marker)
    assert canary_marker in caplog.text


# --- AC7: polling failure is visible, exactly once, without masking ------


@pytest.mark.asyncio
async def test_polling_task_failure_logs_exactly_one_error_naming_exception_type() -> (
    None
):
    from loguru import logger

    async def boom() -> None:
        raise RuntimeError("polling boom")

    records: list[Record] = []

    def _sink(message: Message) -> None:
        records.append(message.record)

    task = asyncio.create_task(boom())
    task.add_done_callback(main._log_polling_task_failure)

    sink_id = logger.add(_sink, level="ERROR")
    try:
        with pytest.raises(RuntimeError):
            await task
    finally:
        logger.remove(sink_id)

    assert len(records) == 1
    assert records[0]["level"].name == "ERROR"
    assert records[0]["extra"]["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_polling_task_failure_callback_leaves_no_unretrieved_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The positive control proves asyncio warnings reach the stdlib logging capture."""
    import gc
    import logging

    async def boom(marker: str) -> None:
        raise RuntimeError(marker)

    with caplog.at_level(logging.ERROR, logger="asyncio"):
        control_task = asyncio.create_task(boom("unretrieved-control-marker"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert control_task.done()
        del control_task
        gc.collect()
        assert any(
            "Task exception was never retrieved" in r.getMessage()
            for r in caplog.records
        )
        assert any(
            "unretrieved-control-marker" in r.getMessage() for r in caplog.records
        )
        caplog.clear()

        task = asyncio.create_task(boom("retrieved-via-callback-marker"))
        task.add_done_callback(main._log_polling_task_failure)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert task.done()
        del task
        gc.collect()

        assert not any(
            "Task exception was never retrieved" in r.getMessage()
            for r in caplog.records
        )
        assert not any(
            "retrieved-via-callback-marker" in r.getMessage() for r in caplog.records
        )


@pytest.mark.asyncio
async def test_log_polling_task_failure_does_not_log_a_cancelled_task() -> None:
    from loguru import logger

    async def wait_forever() -> None:
        await asyncio.Future()

    task = asyncio.create_task(wait_forever())
    await asyncio.sleep(0)
    task.cancel()
    import contextlib

    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()

    records: list[Record] = []

    def _sink(message: Message) -> None:
        records.append(message.record)

    sink_id = logger.add(_sink, level="ERROR")
    try:
        main._log_polling_task_failure(task)
    finally:
        logger.remove(sink_id)

    assert records == []


# --- Boot path wiring: real polling call, start_polling args, profile ----


@pytest.mark.asyncio
async def test_lifespan_registers_the_failure_callback_on_the_real_polling_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Install the sink after startup because setup_logging removes earlier handlers."""
    from loguru import logger

    async def failing_start_polling(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("polling boom via lifespan")

    bot = build_fake_bot()
    _patch_orchestration_factories(
        monkeypatch, bot=bot, start_polling=failing_start_polling
    )

    lifespan_cm = main.lifespan(main.app)
    await lifespan_cm.__aenter__()  # runs setup_logging(), which clears handlers first

    records: list[Record] = []

    def _sink(message: Message) -> None:
        records.append(message.record)

    sink_id = logger.add(_sink, level="ERROR")
    try:
        with pytest.raises(RuntimeError, match="polling boom via lifespan"):
            await main.app.state.polling_task
    finally:
        logger.remove(sink_id)

    await lifespan_cm.__aexit__(None, None, None)

    error_records = [r for r in records if r["level"].name == "ERROR"]
    assert len(error_records) == 1
    assert error_records[0]["extra"]["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_lifespan_starts_polling_with_no_signals_and_bot_session_stays_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Polling must leave signals to the host and the session open for in-flight
    handlers.
    """
    calls: list[dict[str, Any]] = []
    stop_event = asyncio.Event()

    async def recording_start_polling(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)
        await stop_event.wait()

    async def stop_polling(*args: Any, **kwargs: Any) -> None:
        stop_event.set()

    bot = build_fake_bot()
    _patch_orchestration_factories(
        monkeypatch,
        bot=bot,
        start_polling=recording_start_polling,
        stop_polling=stop_polling,
    )

    async with main.lifespan(main.app):
        pass

    assert len(calls) == 1
    assert calls[0]["handle_signals"] is False
    assert calls[0]["close_bot_session"] is False


@pytest.mark.asyncio
async def test_lifespan_cleans_up_after_create_bot_fails_post_redis_ping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation target: deleting the ``except BaseException`` cleanup block
    in ``lifespan`` (storage/engine teardown after a successful Redis check
    but before the polling task exists) would leak the Redis client and
    leave a cached engine behind when e.g. ``create_bot`` raises.
    """

    def failing_create_bot(settings: Settings) -> Bot:
        raise boom

    boom = RuntimeError("create_bot boom")
    dispose_calls: list[None] = []

    async def fake_dispose_engine() -> None:
        dispose_calls.append(None)

    storage = _patch_orchestration_factories(monkeypatch, bot=cast(Bot, object()))
    monkeypatch.setattr(main, "create_bot", failing_create_bot)
    monkeypatch.setattr(main, "dispose_engine", fake_dispose_engine)

    close_calls: list[None] = []
    real_close = storage.close

    async def spying_close() -> None:
        close_calls.append(None)
        await real_close()

    monkeypatch.setattr(storage, "close", spying_close)

    with pytest.raises(RuntimeError) as exc_info:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when create_bot fails")

    assert exc_info.value is boom
    assert len(close_calls) == 1
    assert len(dispose_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing_method",
    [SetMyDescription, SetMyShortDescription, SetMyCommands],
    ids=["description-fails", "short-description-fails", "commands-fail"],
)
async def test_lifespan_starts_polling_after_a_single_profile_call_fails_with_warning(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failing_method: type[TelegramMethod[Any]],
) -> None:
    """Capture stderr because the warning precedes lifespan yielding control."""

    async def responder(method: TelegramMethod[Any]) -> Any:
        if isinstance(method, failing_method):
            raise RuntimeError(f"{failing_method.__name__} boom")
        return True

    bot = build_fake_bot(responder=responder)
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch, bot=bot, start_polling=start_polling, stop_polling=stop_polling
    )

    async with main.lifespan(main.app):
        assert not main.app.state.polling_task.done()

    err = capsys.readouterr().err
    assert err.count("Failed to set bot") == 1
    assert f"{failing_method.__name__} boom" in err


# --- AC8: shutdown order --------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.events: list[str] = []


class _FakeShutdownBotSession:
    def __init__(self, recorder: _Recorder, *, raises: Exception | None = None) -> None:
        self._recorder = recorder
        self._raises = raises

    async def close(self) -> None:
        self._recorder.events.append("close_bot_session")
        if self._raises is not None:
            raise self._raises


class _FakeShutdownBot:
    def __init__(self, recorder: _Recorder, *, raises: Exception | None = None) -> None:
        self.session = _FakeShutdownBotSession(recorder, raises=raises)


class _FakeShutdownHttpClient:
    def __init__(self, recorder: _Recorder, *, raises: Exception | None = None) -> None:
        self._recorder = recorder
        self._raises = raises

    async def aclose(self) -> None:
        self._recorder.events.append("close_http_client")
        if self._raises is not None:
            raise self._raises


class _FakeShutdownStorage:
    def __init__(self, recorder: _Recorder, *, raises: Exception | None = None) -> None:
        self._recorder = recorder
        self._raises = raises

    async def close(self) -> None:
        self._recorder.events.append("close_storage")
        if self._raises is not None:
            raise self._raises


class _FakeShutdownEventIsolation:
    def __init__(self, recorder: _Recorder, raises: Exception | None) -> None:
        self._recorder = recorder
        self._raises = raises

    async def close(self) -> None:
        self._recorder.events.append("close_event_isolation")
        if self._raises is not None:
            raise self._raises


class _FakeShutdownDispatcher:
    def __init__(
        self,
        recorder: _Recorder,
        *,
        stop_event: asyncio.Event,
        raises: Exception | None = None,
        isolation_raises: Exception | None = None,
    ) -> None:
        self._recorder = recorder
        self._stop_event = stop_event
        self._raises = raises
        self.fsm = SimpleNamespace(
            events_isolation=_FakeShutdownEventIsolation(recorder, isolation_raises)
        )

    async def stop_polling(self) -> None:
        self._recorder.events.append("stop_polling")
        self._stop_event.set()
        if self._raises is not None:
            raise self._raises


class _FakeShutdownWbAccess:
    """The WB access provider's ``aclose``: records, optionally fails or hangs."""

    def __init__(
        self,
        recorder: _Recorder,
        *,
        raises: Exception | None = None,
        hangs: bool = False,
    ) -> None:
        self._recorder = recorder
        self._raises = raises
        self._hangs = hangs

    async def aclose(self) -> None:
        self._recorder.events.append("close_wb_access")
        if self._raises is not None:
            raise self._raises
        if self._hangs:
            await asyncio.Event().wait()


class _FakeShutdownOzonAccess:
    """The Ozon access provider's ``aclose``: records, optionally fails or hangs."""

    def __init__(
        self,
        recorder: _Recorder,
        *,
        raises: Exception | None = None,
        hangs: bool = False,
    ) -> None:
        self._recorder = recorder
        self._raises = raises
        self._hangs = hangs

    async def aclose(self) -> None:
        self._recorder.events.append("close_ozon_access")
        if self._raises is not None:
            raise self._raises
        if self._hangs:
            await asyncio.Event().wait()


class _FakeShutdownOzonSession:
    """``OzonSession.aclose``: records, optionally fails."""

    def __init__(self, recorder: _Recorder, *, raises: Exception | None = None) -> None:
        self._recorder = recorder
        self._raises = raises

    async def aclose(self) -> None:
        self._recorder.events.append("close_ozon_session")
        if self._raises is not None:
            raise self._raises


class _RecordingStopEvent(asyncio.Event):
    """The scheduler's ``stop_event``; ``set()`` records the first step."""

    def __init__(self, recorder: _Recorder, raises: Exception | None = None) -> None:
        super().__init__()
        self._recorder = recorder
        self._raises = raises

    def set(self) -> None:
        self._recorder.events.append("signal_scheduler_stop")
        super().set()
        if self._raises is not None:
            raise self._raises


class _ShutdownDoubles(NamedTuple):
    dispatcher: Dispatcher
    polling_task: asyncio.Task[None]
    scheduler_task: asyncio.Task[None]
    stop_event: asyncio.Event
    bot: Bot
    http_client: httpx.AsyncClient
    storage: RedisStorage
    wb_access: BrowserWbAccessProvider
    ozon_access: BrowserOzonAccessProvider
    ozon_session: OzonSession

    async def shutdown(self) -> None:
        await main._shutdown(*self)


def _build_shutdown_doubles(
    recorder: _Recorder,
    *,
    stop_polling_raises: Exception | None = None,
    signal_scheduler_stop_raises: Exception | None = None,
    close_bot_session_raises: Exception | None = None,
    close_http_client_raises: Exception | None = None,
    close_storage_raises: Exception | None = None,
    close_event_isolation_raises: Exception | None = None,
    close_wb_access_raises: Exception | None = None,
    close_wb_access_hangs: bool = False,
    close_ozon_access_raises: Exception | None = None,
    close_ozon_access_hangs: bool = False,
    close_ozon_session_raises: Exception | None = None,
    already_done: bool = False,
    scheduler_ignores_stop: bool = False,
    scheduler_dies_with: Exception | None = None,
) -> _ShutdownDoubles:
    polling_event = asyncio.Event()

    async def polling_stub() -> None:
        await polling_event.wait()

    polling_task = asyncio.create_task(polling_stub())
    if already_done:
        polling_event.set()

    stop_event = _RecordingStopEvent(recorder, signal_scheduler_stop_raises)

    async def scheduler_stub() -> None:
        if scheduler_dies_with is not None:
            raise scheduler_dies_with
        if scheduler_ignores_stop:
            await asyncio.Event().wait()
        await stop_event.wait()

    scheduler_task = asyncio.create_task(scheduler_stub())

    dispatcher = _FakeShutdownDispatcher(
        recorder,
        stop_event=polling_event,
        raises=stop_polling_raises,
        isolation_raises=close_event_isolation_raises,
    )
    bot = _FakeShutdownBot(recorder, raises=close_bot_session_raises)
    http_client = _FakeShutdownHttpClient(recorder, raises=close_http_client_raises)
    storage = _FakeShutdownStorage(recorder, raises=close_storage_raises)
    wb_access = _FakeShutdownWbAccess(
        recorder, raises=close_wb_access_raises, hangs=close_wb_access_hangs
    )
    ozon_access = _FakeShutdownOzonAccess(
        recorder, raises=close_ozon_access_raises, hangs=close_ozon_access_hangs
    )
    ozon_session = _FakeShutdownOzonSession(recorder, raises=close_ozon_session_raises)
    return _ShutdownDoubles(
        cast(Dispatcher, dispatcher),
        polling_task,
        scheduler_task,
        stop_event,
        cast(Bot, bot),
        cast(httpx.AsyncClient, http_client),
        cast(RedisStorage, storage),
        cast(BrowserWbAccessProvider, wb_access),
        cast(BrowserOzonAccessProvider, ozon_access),
        cast(OzonSession, ozon_session),
    )


def _patch_generic_shutdown_steps(
    monkeypatch: pytest.MonkeyPatch,
    recorder: _Recorder,
    doubles: _ShutdownDoubles,
    *,
    wait_polling_task_raises: Exception | None = None,
    wait_scheduler_task_raises: Exception | None = None,
    wait_inflight_raises: Exception | None = None,
    dispose_engine_raises: Exception | None = None,
) -> None:
    """Shorten the scheduler budget and record only the first wait for each task."""
    real_wait = asyncio.wait

    async def recording_wait(tasks: Any, **kwargs: Any) -> Any:
        if doubles.polling_task in tasks:
            recorder.events.append("wait_polling_task")
            if wait_polling_task_raises is not None:
                raise wait_polling_task_raises
        elif doubles.scheduler_task in tasks:
            if "wait_scheduler_task" not in recorder.events:
                recorder.events.append("wait_scheduler_task")
                if wait_scheduler_task_raises is not None:
                    raise wait_scheduler_task_raises
        return await real_wait(tasks, **kwargs)

    monkeypatch.setattr(asyncio, "wait", recording_wait)
    monkeypatch.setattr(main, "_SCHEDULER_STOP_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(main, "_SCHEDULER_CANCEL_TIMEOUT_SECONDS", 0.05)

    async def fake_wait_for_inflight_updates(
        dispatcher: Any,
        timeout: float,  # noqa: ASYNC109 -- mirrors app.bot.setup.wait_for_inflight_updates
    ) -> bool:
        recorder.events.append("wait_inflight_updates")
        if wait_inflight_raises is not None:
            raise wait_inflight_raises
        return True

    monkeypatch.setattr(
        main, "wait_for_inflight_updates", fake_wait_for_inflight_updates
    )

    async def fake_dispose_engine() -> None:
        recorder.events.append("dispose_engine")
        if dispose_engine_raises is not None:
            raise dispose_engine_raises

    monkeypatch.setattr(main, "dispose_engine", fake_dispose_engine)


_EXPECTED_ORDER = [
    "signal_scheduler_stop",
    "close_wb_access",
    "close_ozon_access",
    "stop_polling",
    "wait_polling_task",
    "wait_inflight_updates",
    "wait_scheduler_task",
    "close_bot_session",
    "close_http_client",
    "close_ozon_session",
    "close_storage",
    "close_event_isolation",
    "dispose_engine",
]


@pytest.mark.asyncio
async def test_shutdown_runs_all_steps_in_the_exact_documented_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _Recorder()
    doubles = _build_shutdown_doubles(recorder)
    _patch_generic_shutdown_steps(monkeypatch, recorder, doubles)

    await doubles.shutdown()

    assert recorder.events == _EXPECTED_ORDER
    assert doubles.scheduler_task.done()
    assert not doubles.scheduler_task.cancelled()


@pytest.mark.asyncio
async def test_shutdown_cancels_polling_that_has_not_started_instead_of_hanging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``stop_polling`` raises before aiogram takes its lock; the wait must end."""
    recorder = _Recorder()
    doubles = _build_shutdown_doubles(recorder)
    doubles.polling_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await doubles.polling_task

    async def stuck() -> None:
        await asyncio.Event().wait()

    stuck_task = asyncio.create_task(stuck())

    class _NotStarted:
        async def stop_polling(self) -> None:
            recorder.events.append("stop_polling")
            raise RuntimeError("Polling is not started")

    _patch_generic_shutdown_steps(monkeypatch, recorder, doubles)
    await asyncio.wait_for(
        main._shutdown(
            cast(Dispatcher, _NotStarted()),
            stuck_task,
            doubles.scheduler_task,
            doubles.stop_event,
            doubles.bot,
            doubles.http_client,
            doubles.storage,
            doubles.wb_access,
            doubles.ozon_access,
            doubles.ozon_session,
        ),
        timeout=2,
    )

    assert stuck_task.cancelled()
    assert "stop_polling" in recorder.events
    assert "dispose_engine" in recorder.events


@pytest.mark.asyncio
async def test_shutdown_continues_when_dispatcher_never_finishes_stopping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _Recorder()
    doubles = _build_shutdown_doubles(recorder)
    _patch_generic_shutdown_steps(monkeypatch, recorder, doubles)
    monkeypatch.setattr(main, "_POLLING_STOP_TIMEOUT_SECONDS", 0.01)

    async def stuck_stop() -> None:
        recorder.events.append("stop_polling")
        await asyncio.Event().wait()

    monkeypatch.setattr(doubles.dispatcher, "stop_polling", stuck_stop)
    try:
        await asyncio.wait_for(doubles.shutdown(), timeout=1)
        assert doubles.polling_task.cancelled()
        assert recorder.events == _EXPECTED_ORDER
    finally:
        for task in (doubles.polling_task, doubles.scheduler_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(
            doubles.polling_task, doubles.scheduler_task, return_exceptions=True
        )


@pytest.mark.asyncio
async def test_await_polling_task_cancels_when_the_wait_budget_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "_POLLING_STOP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(main, "_SCHEDULER_CANCEL_TIMEOUT_SECONDS", 1.0)

    async def stuck() -> None:
        await asyncio.Event().wait()

    task = asyncio.create_task(stuck())
    await main._await_polling_task(task)

    assert task.cancelled()


@pytest.mark.asyncio
async def test_await_polling_task_logs_when_cancellation_does_not_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "_POLLING_STOP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(main, "_SCHEDULER_CANCEL_TIMEOUT_SECONDS", 0.01)

    async def immune() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(30)

    task = asyncio.create_task(immune())
    await main._await_polling_task(task)

    assert not task.done()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_shutdown_skips_stop_polling_when_task_already_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _Recorder()
    doubles = _build_shutdown_doubles(recorder, already_done=True)
    await (
        doubles.polling_task
    )  # make "already done" genuinely true before _shutdown runs
    _patch_generic_shutdown_steps(monkeypatch, recorder, doubles)

    await doubles.shutdown()

    assert "stop_polling" not in recorder.events
    assert recorder.events == [
        step for step in _EXPECTED_ORDER if step != "stop_polling"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_step", _EXPECTED_ORDER)
async def test_shutdown_continues_after_one_step_fails_and_logs_exactly_that_step(
    monkeypatch: pytest.MonkeyPatch, failing_step: str
) -> None:
    from loguru import logger

    recorder = _Recorder()
    boom = RuntimeError(f"{failing_step} boom")

    doubles_kwargs: dict[str, Any] = {}
    generic_kwargs: dict[str, Any] = {}
    if failing_step == "signal_scheduler_stop":
        doubles_kwargs["signal_scheduler_stop_raises"] = boom
    elif failing_step == "stop_polling":
        doubles_kwargs["stop_polling_raises"] = boom
    elif failing_step == "close_wb_access":
        doubles_kwargs["close_wb_access_raises"] = boom
    elif failing_step == "close_ozon_access":
        doubles_kwargs["close_ozon_access_raises"] = boom
    elif failing_step == "close_ozon_session":
        doubles_kwargs["close_ozon_session_raises"] = boom
    elif failing_step == "close_bot_session":
        doubles_kwargs["close_bot_session_raises"] = boom
    elif failing_step == "close_http_client":
        doubles_kwargs["close_http_client_raises"] = boom
    elif failing_step == "close_storage":
        doubles_kwargs["close_storage_raises"] = boom
    elif failing_step == "close_event_isolation":
        doubles_kwargs["close_event_isolation_raises"] = boom
    elif failing_step == "wait_polling_task":
        generic_kwargs["wait_polling_task_raises"] = boom
    elif failing_step == "wait_scheduler_task":
        generic_kwargs["wait_scheduler_task_raises"] = boom
    elif failing_step == "wait_inflight_updates":
        generic_kwargs["wait_inflight_raises"] = boom
    elif failing_step == "dispose_engine":
        generic_kwargs["dispose_engine_raises"] = boom

    doubles = _build_shutdown_doubles(recorder, **doubles_kwargs)
    _patch_generic_shutdown_steps(monkeypatch, recorder, doubles, **generic_kwargs)

    records: list[Record] = []

    def _sink(message: Message) -> None:
        records.append(message.record)

    sink_id = logger.add(_sink, level="ERROR")
    try:
        await doubles.shutdown()
    finally:
        logger.remove(sink_id)

    # All twelve steps still ran, in order, despite the one failure.
    assert recorder.events == _EXPECTED_ORDER

    error_records = [r for r in records if r["level"].name == "ERROR"]
    assert len(error_records) == 1
    assert error_records[0]["extra"]["shutdown_step"] == failing_step
    assert error_records[0]["extra"]["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_shutdown_does_not_swallow_an_external_cancelled_error() -> None:
    """Cancellation must propagate through cleanup instead of being logged and
    absorbed.
    """
    recorder = _Recorder()
    doubles = _build_shutdown_doubles(recorder, already_done=True)
    await doubles.polling_task

    async def cancelling_dispose_engine() -> None:
        raise asyncio.CancelledError

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(main, "dispose_engine", cancelling_dispose_engine)
        with pytest.raises(asyncio.CancelledError):
            await doubles.shutdown()


# --- PAB-069 AC9: bounded wait for the scheduler ---------------------------


def _capture_records(level: str) -> tuple[list[Record], int]:
    from loguru import logger

    records: list[Record] = []

    def _sink(message: Message) -> None:
        records.append(message.record)

    return records, logger.add(_sink, level=level)


@pytest.mark.asyncio
async def test_shutdown_cancels_a_scheduler_that_ignores_stop_after_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutations: drop ``scheduler_task.cancel()`` (the task stays alive and the
    ``cancelled()`` check fails); drop the timeout warning; wait without a
    timeout (the test would hang -- bounded by the ``wait_for``)."""
    from loguru import logger

    recorder = _Recorder()
    doubles = _build_shutdown_doubles(recorder, scheduler_ignores_stop=True)
    _patch_generic_shutdown_steps(monkeypatch, recorder, doubles)
    records, sink_id = _capture_records("WARNING")

    try:
        await asyncio.wait_for(doubles.shutdown(), 5)
    finally:
        logger.remove(sink_id)
        if not doubles.scheduler_task.done():
            doubles.scheduler_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await doubles.scheduler_task

    assert doubles.scheduler_task.cancelled()
    warnings = [r["message"] for r in records if r["level"].name == "WARNING"]
    assert len(warnings) == 1
    assert "scheduler" in warnings[0]
    assert "Timed out" in warnings[0]
    # The steps after the scheduler wait still ran.
    assert recorder.events[-6:] == [
        "close_bot_session",
        "close_http_client",
        "close_ozon_session",
        "close_storage",
        "close_event_isolation",
        "dispose_engine",
    ]


@pytest.mark.asyncio
async def test_shutdown_warns_again_when_the_scheduler_survives_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loguru import logger

    recorder = _Recorder()
    doubles = _build_shutdown_doubles(recorder)
    release = asyncio.Event()

    async def stubborn() -> None:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    doubles = doubles._replace(scheduler_task=asyncio.create_task(stubborn()))
    _patch_generic_shutdown_steps(monkeypatch, recorder, doubles)
    records, sink_id = _capture_records("WARNING")

    try:
        await asyncio.wait_for(doubles.shutdown(), 5)
    finally:
        logger.remove(sink_id)
        release.set()
        await doubles.scheduler_task

    messages = [r["message"] for r in records if r["level"].name == "WARNING"]
    assert len(messages) == 2
    assert "Timed out" in messages[0]
    assert "did not finish after cancellation" in messages[1]


@pytest.mark.asyncio
async def test_dead_scheduler_is_logged_once_by_the_callback_not_by_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation: ``await scheduler_task`` in the wait step -- it would re-raise
    the stored exception, ``_run_steps`` would log it again as a failed step
    (two ERROR records instead of one)."""
    from loguru import logger

    recorder = _Recorder()
    doubles = _build_shutdown_doubles(
        recorder, scheduler_dies_with=RuntimeError("scheduler boom")
    )
    doubles.scheduler_task.add_done_callback(main._log_scheduler_task_failure)
    _patch_generic_shutdown_steps(monkeypatch, recorder, doubles)
    records, sink_id = _capture_records("ERROR")

    try:
        await doubles.shutdown()
    finally:
        logger.remove(sink_id)

    assert len(records) == 1
    assert records[0]["extra"]["error_type"] == "RuntimeError"
    assert "Scheduler" in records[0]["message"]
    assert "scheduler boom" in records[0]["message"]
    assert recorder.events == _EXPECTED_ORDER


@pytest.mark.asyncio
async def test_scheduler_failure_callback_ignores_a_cancelled_task() -> None:
    from loguru import logger

    task = asyncio.create_task(asyncio.Event().wait())
    await asyncio.sleep(0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    records, sink_id = _capture_records("ERROR")
    try:
        main._log_scheduler_task_failure(cast("asyncio.Task[None]", task))
    finally:
        logger.remove(sink_id)

    assert records == []


# --- AC8(c)/(d): a real in-flight handler, through the whole lifespan ----


def _capture_dispatcher_factory(
    box: list[Dispatcher], *, start_polling: StartPolling, stop_polling: StartPolling
) -> Any:
    def factory(storage: RedisStorage, *rest: Any) -> Dispatcher:
        dispatcher = _build_bare_dispatcher(
            storage, start_polling=start_polling, stop_polling=stop_polling
        )
        box.append(dispatcher)
        return dispatcher

    return factory


@pytest.mark.asyncio
async def test_shutdown_waits_for_an_in_flight_handler_before_closing_bot_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC8(c): a handler already running when shutdown starts must finish
    -- and its own reply must be observably "sent" -- before the ``Bot``
    session is closed underneath it.
    """
    bot = build_fake_bot()
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch, bot=bot, start_polling=start_polling, stop_polling=stop_polling
    )
    dispatcher_box: list[Dispatcher] = []
    monkeypatch.setattr(
        main,
        "create_dispatcher",
        _capture_dispatcher_factory(
            dispatcher_box, start_polling=start_polling, stop_polling=stop_polling
        ),
    )

    events: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()
    reached_wait_inflight = asyncio.Event()

    async def slow_handler(event: Any, data: dict[str, Any]) -> None:
        started.set()
        await release.wait()
        events.append("handler_finished")

    real_close = bot.session.close

    async def recording_close() -> None:
        events.append("close_bot_session")
        await real_close()

    monkeypatch.setattr(bot.session, "close", recording_close)

    real_wait_for_inflight_updates = wait_for_inflight_updates

    async def observing_wait_for_inflight_updates(
        dispatcher: Any,
        timeout: float,  # noqa: ASYNC109 -- mirrors app.bot.setup.wait_for_inflight_updates
    ) -> bool:
        reached_wait_inflight.set()
        return await real_wait_for_inflight_updates(dispatcher, timeout)

    monkeypatch.setattr(
        main, "wait_for_inflight_updates", observing_wait_for_inflight_updates
    )

    lifespan_cm = main.lifespan(main.app)
    await lifespan_cm.__aenter__()

    dispatcher = dispatcher_box[0]
    tracker: InFlightUpdatesTracker = dispatcher[_INFLIGHT_KEY]
    handler_task = asyncio.create_task(tracker(slow_handler, Update(update_id=1), {}))
    await started.wait()

    shutdown_task = asyncio.create_task(lifespan_cm.__aexit__(None, None, None))
    async with asyncio.timeout(1):
        await reached_wait_inflight.wait()

    assert not handler_task.done()
    assert bot.session.closed is False  # type: ignore[attr-defined]

    release.set()
    async with asyncio.timeout(1):
        await shutdown_task
    await handler_task

    assert events == ["handler_finished", "close_bot_session"]
    assert bot.session.closed is True  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_in_flight_handler_through_the_real_create_dispatcher_is_tracked() -> (
    None
):
    """Feed an update through the real dispatcher to test middleware registration."""
    from aiogram.fsm.storage.memory import MemoryStorage

    # ``MemoryStorage``, not ``RedisStorage(redis=_FakeRedisClient())``:
    # a real ``feed_update`` resolves FSM state through the storage before
    # the handler runs, and the ping/aclose-only fake used by the
    # orchestration-level tests elsewhere in this file does not implement
    # the Redis commands that path needs.
    dispatcher = create_dispatcher(
        MemoryStorage(),
        async_sessionmaker(class_=AsyncSession),
        httpx.AsyncClient(),
        50,
        stub_client_factory(),
    )

    started = asyncio.Event()
    release = asyncio.Event()
    events: list[str] = []

    extra_router = Router(name="test-slow-handler")

    @extra_router.message()
    async def slow_handler(message: TgMessage) -> None:
        started.set()
        await release.wait()
        events.append("handler_finished")

    dispatcher.include_router(extra_router)
    # The root's ``fallback`` router answers any message in the empty state,
    # so the slow handler must be asked first.
    dispatcher.sub_routers.insert(0, dispatcher.sub_routers.pop())

    bot = build_fake_bot()
    update = make_command_update(
        "not-a-registered-command", chat_id=777_777, user_id=777_777
    )

    handler_task = asyncio.create_task(dispatcher.feed_update(bot, update))
    await started.wait()

    assert await wait_for_inflight_updates(dispatcher, 0.01) is False

    release.set()
    await handler_task

    assert await wait_for_inflight_updates(dispatcher, 1) is True
    assert events == ["handler_finished"]


@pytest.mark.asyncio
async def test_real_polling_drains_an_update_blocked_in_fsm_before_closing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    reading_state = asyncio.Event()
    release_state = asyncio.Event()
    next_poll = asyncio.Event()
    requesting_shutdown = asyncio.Event()
    draining_updates = asyncio.Event()
    update = make_command_update("offline-update", chat_id=41, user_id=42)
    received_offsets: list[int | None] = []
    update_tasks: list[asyncio.Task[Any]] = []

    class RedisClient(_FakeRedisClient):
        async def get(self, key: str) -> None:
            task = asyncio.current_task()
            assert task is not None
            update_tasks.append(task)
            events.append("fsm_read_started")
            reading_state.set()
            await release_state.wait()
            events.append("fsm_read_finished")

        async def aclose(self, close_connection_pool: bool = True) -> None:
            events.append("close_storage")
            await super().aclose(close_connection_pool)

    class Isolation(BaseEventIsolation):
        @contextlib.asynccontextmanager
        async def lock(self, key: StorageKey) -> AsyncIterator[None]:
            events.append("isolation_entered")
            try:
                yield
            finally:
                events.append("isolation_exited")

        async def close(self) -> None:
            events.append("close_event_isolation")

    async def respond(method: TelegramMethod[Any]) -> object:
        if isinstance(method, GetUpdates):
            received_offsets.append(method.offset)
            if len(received_offsets) == 1:
                return [update]
            next_poll.set()
            try:
                await asyncio.Event().wait()
            finally:
                events.append("long_poll_ended")
        return True

    async def custom_shutdown_hook() -> None:
        events.append("shutdown_hook")

    async def handle(message: TgMessage) -> None:
        assert message.text == "/offline-update"
        events.append("handler_finished")

    async def dispose_engine() -> None:
        events.append("dispose_engine")

    def dispatcher_factory(*args: Any) -> Dispatcher:
        dispatcher = create_dispatcher(*args)
        dispatcher.fsm.events_isolation = Isolation()
        dispatcher.shutdown.register(custom_shutdown_hook)
        dispatcher.message.register(handle)
        return dispatcher

    async def observe_drain(
        dispatcher: Dispatcher,
        timeout: float,  # noqa: ASYNC109 -- mirrors app.bot.setup.wait_for_inflight_updates
    ) -> bool:
        draining_updates.set()
        return await wait_for_inflight_updates(dispatcher, timeout)

    bot = build_fake_bot(responder=respond)
    redis = RedisClient()
    _patch_orchestration_factories(monkeypatch, bot=bot, redis_client=redis)
    monkeypatch.setattr(main, "create_dispatcher", dispatcher_factory)
    monkeypatch.setattr(main, "dispose_engine", dispose_engine)
    monkeypatch.setattr(main, "wait_for_inflight_updates", observe_drain)

    async def run_lifespan() -> None:
        async with main.lifespan(main.app):
            await requesting_shutdown.wait()

    task = asyncio.create_task(run_lifespan())
    before_release = [
        "isolation_entered",
        "fsm_read_started",
        "long_poll_ended",
        "shutdown_hook",
    ]
    try:
        async with asyncio.timeout(2):
            await reading_state.wait()
            await next_poll.wait()
            requesting_shutdown.set()
            await draining_updates.wait()
        assert received_offsets == [None, update.update_id + 1]
        assert main.app.state.polling_task.done()
        assert not task.done()
        assert len(update_tasks) == 1 and not update_tasks[0].done()
        assert bot.session.closed is False  # type: ignore[attr-defined]
        assert events == before_release
    finally:
        requesting_shutdown.set()
        release_state.set()
        async with asyncio.timeout(2):
            await task
            for update_task in update_tasks:
                await update_task

    assert bot.session.closed is True  # type: ignore[attr-defined]
    assert redis.aclose_calls == 1
    assert events == [
        *before_release,
        "fsm_read_finished",
        "handler_finished",
        "isolation_exited",
        "close_storage",
        "close_event_isolation",
        "dispose_engine",
    ]


@pytest.mark.asyncio
async def test_shutdown_does_not_hang_on_a_handler_slower_than_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC8(d): a handler that never finishes must not hang shutdown --
    ``_await_inflight_updates`` times out, logs a ``WARNING``, and
    shutdown proceeds to close the bot session regardless.
    """
    from loguru import logger

    monkeypatch.setattr(main, "_INFLIGHT_UPDATES_TIMEOUT_SECONDS", 0.05)

    bot = build_fake_bot()
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch, bot=bot, start_polling=start_polling, stop_polling=stop_polling
    )
    dispatcher_box: list[Dispatcher] = []
    monkeypatch.setattr(
        main,
        "create_dispatcher",
        _capture_dispatcher_factory(
            dispatcher_box, start_polling=start_polling, stop_polling=stop_polling
        ),
    )

    started = asyncio.Event()
    never_release = asyncio.Event()

    async def hanging_handler(event: Any, data: dict[str, Any]) -> None:
        started.set()
        await never_release.wait()

    records: list[Record] = []

    def _sink(message: Message) -> None:
        records.append(message.record)

    lifespan_cm = main.lifespan(main.app)
    await lifespan_cm.__aenter__()  # runs setup_logging(), which clears handlers first

    handler_task: asyncio.Task[None] | None = None
    sink_id = logger.add(_sink, level="WARNING")
    try:
        dispatcher = dispatcher_box[0]
        tracker: InFlightUpdatesTracker = dispatcher[_INFLIGHT_KEY]
        handler_task = asyncio.create_task(
            tracker(hanging_handler, Update(update_id=1), {})
        )
        await started.wait()

        # AC8(d): shutdown must not hang -- bounded wait proves it.
        async with asyncio.timeout(2):
            await lifespan_cm.__aexit__(None, None, None)
    finally:
        logger.remove(sink_id)
        never_release.set()
        if handler_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await handler_task

    assert bot.session.closed is True  # type: ignore[attr-defined]
    warning_records = [r for r in records if r["level"].name == "WARNING"]
    assert any("Timed out" in r["message"] for r in warning_records)


# --- PAB-068 AC7: shared httpx.AsyncClient owned by lifespan ---------------


@pytest.fixture
def created_http_clients(monkeypatch: pytest.MonkeyPatch) -> list[httpx.AsyncClient]:
    """Record every ``httpx.AsyncClient`` built while the test runs."""
    instances: list[httpx.AsyncClient] = []
    real_client = httpx.AsyncClient

    class _RecordingClient(real_client):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            instances.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", _RecordingClient)
    return instances


@pytest.mark.asyncio
async def test_lifespan_hands_sessionmaker_one_http_client_and_limit_to_dispatcher(
    monkeypatch: pytest.MonkeyPatch, created_http_clients: list[httpx.AsyncClient]
) -> None:
    """Settings carry timeout 7.5 and limit 13 (not the defaults), so passing
    a default or swapping arguments is visible."""
    start_polling, stop_polling = _controlled_polling()
    calls: list[tuple[Any, ...]] = []
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        dispatcher_calls=calls,
    )

    async with main.lifespan(main.app):
        assert len(created_http_clients) == 1
        client = created_http_clients[0]
        assert client.is_closed is False

    assert len(calls) == 1
    _storage, session_factory, passed_client, max_products, _factory = calls[0]
    assert session_factory is _SESSION_FACTORY
    assert passed_client is client
    assert client.timeout == httpx.Timeout(7.5)
    assert max_products == 13
    assert client.is_closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_factory", ["create_bot", "configure_bot_profile"])
async def test_lifespan_closes_client_storage_and_engine_when_startup_fails(
    monkeypatch: pytest.MonkeyPatch,
    created_http_clients: list[httpx.AsyncClient],
    failing_factory: str,
) -> None:
    boom = RuntimeError(f"{failing_factory} boom")

    def raising(*args: Any, **kwargs: Any) -> Any:
        raise boom

    async def raising_async(*args: Any, **kwargs: Any) -> None:
        raise boom

    storage = _patch_orchestration_factories(monkeypatch, bot=build_fake_bot())
    monkeypatch.setattr(
        main,
        failing_factory,
        raising if failing_factory == "create_bot" else raising_async,
    )
    dispose_calls: list[None] = []

    async def fake_dispose_engine() -> None:
        dispose_calls.append(None)

    monkeypatch.setattr(main, "dispose_engine", fake_dispose_engine)
    storage_closes: list[None] = []
    real_close = storage.close

    async def spying_close() -> None:
        storage_closes.append(None)
        await real_close()

    monkeypatch.setattr(storage, "close", spying_close)

    with pytest.raises(RuntimeError) as exc_info:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when startup fails")

    assert exc_info.value is boom
    assert len(created_http_clients) == 1
    assert created_http_clients[0].is_closed is True
    assert len(storage_closes) == 1
    assert len(dispose_calls) == 1


# --- PAB-069: scheduler wiring in lifespan (Р1, Р3; AC8, AC12, AC13) --------


@pytest.mark.asyncio
async def test_lifespan_builds_services_then_polling_then_scheduler_with_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-default settings expose accidental use of defaults."""
    events: list[str] = []
    price_service_kwargs: list[dict[str, Any]] = []
    notification_bots: list[Bot] = []
    notification_keyboards: list[Callable[[int], InlineKeyboardMarkup]] = []
    dispatcher_calls: list[tuple[Any, ...]] = []
    real_notification_service = NotificationService

    def recording_notification(
        bot: Bot, *, alert_keyboard: Callable[[int], InlineKeyboardMarkup]
    ) -> Any:
        events.append("notification_service")
        notification_bots.append(bot)
        notification_keyboards.append(alert_keyboard)
        return real_notification_service(bot, alert_keyboard=alert_keyboard)

    class _RecordingPriceService:
        def __init__(self, **kwargs: Any) -> None:
            events.append("price_service")
            price_service_kwargs.append(kwargs)

    stop_polling_event = asyncio.Event()

    async def start_polling(*args: Any, **kwargs: Any) -> None:
        events.append("polling_started")
        await stop_polling_event.wait()

    async def stop_polling(*args: Any, **kwargs: Any) -> None:
        stop_polling_event.set()

    loop_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def recording_loop(*args: Any, **kwargs: Any) -> None:
        events.append("scheduler_started")
        loop_calls.append((args, kwargs))
        await kwargs["stop_event"].wait()

    bot = build_fake_bot()
    clients: list[httpx.AsyncClient] = []
    real_client = httpx.AsyncClient

    def recording_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        client = real_client(*args, **kwargs)
        clients.append(client)
        return client

    _patch_orchestration_factories(
        monkeypatch,
        bot=bot,
        start_polling=start_polling,
        stop_polling=stop_polling,
        scheduler_loop=recording_loop,
        dispatcher_calls=dispatcher_calls,
    )
    monkeypatch.setattr(main, "NotificationService", recording_notification)
    monkeypatch.setattr(main, "PriceService", _RecordingPriceService)
    monkeypatch.setattr(httpx, "AsyncClient", recording_client)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert events == [
            "notification_service",
            "price_service",
            "polling_started",
            "scheduler_started",
        ]

    assert notification_bots == [bot]
    # PAB-097 AC3: the assembled service carries the real notice keyboard.
    assert notification_keyboards == [notice_keyboard]
    kwargs = price_service_kwargs[0]
    assert kwargs["alert_cooldown_seconds"] == 4321
    assert kwargs["http_client"] is clients[0]
    assert kwargs["product_repo_factory"] is ProductRepository
    assert kwargs["alert_repo_factory"] is AlertRepository
    assert kwargs["user_repo_factory"] is UserRepository
    # PAB-079: one factory object serves the scheduler and the dispatcher.
    assert kwargs["client_factory"] is dispatcher_calls[0][4]
    assert isinstance(kwargs["notification_service"], real_notification_service)

    (loop_args, loop_kwargs), *rest = loop_calls
    assert rest == []
    assert isinstance(loop_args[0], _RecordingPriceService)
    assert loop_args[1] is _SESSION_FACTORY
    assert loop_kwargs["interval_seconds"] == 777
    assert loop_kwargs["concurrency"] == 3


@pytest.mark.asyncio
async def test_lifespan_stops_the_scheduler_through_its_stop_event_not_by_cancelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation: drop the ``signal_scheduler_stop`` step or hand the loop an
    event other than the one ``_shutdown`` sets (the task would then be
    cancelled after the shortened budget, not finish)."""
    monkeypatch.setattr(main, "_SCHEDULER_STOP_TIMEOUT_SECONDS", 0.05)
    loop_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        loop_calls=loop_calls,
    )

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        stop_event = loop_calls[0][1]["stop_event"]
        assert not stop_event.is_set()

    assert stop_event.is_set()
    assert main.app.state.scheduler_task.done()
    assert not main.app.state.scheduler_task.cancelled()


@pytest.mark.asyncio
async def test_lifespan_registers_the_failure_callback_on_the_scheduler_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation: drop ``scheduler_task.add_done_callback(...)`` -- nothing else
    logs the scheduler's death. The sink stays through shutdown, which awaits
    the dead task: still exactly one record."""
    from loguru import logger

    async def failing_loop(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("scheduler boom via lifespan")

    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        scheduler_loop=failing_loop,
    )

    lifespan_cm = main.lifespan(main.app)
    await lifespan_cm.__aenter__()  # setup_logging() clears handlers first
    records, sink_id = _capture_records("ERROR")
    try:
        with pytest.raises(RuntimeError, match="scheduler boom via lifespan"):
            await main.app.state.scheduler_task
        await lifespan_cm.__aexit__(None, None, None)
    finally:
        logger.remove(sink_id)

    # The sink also receives the PAB-078 CRITICAL record; this test is about ERROR.
    records = [r for r in records if r["level"].name == "ERROR"]
    assert len(records) == 1
    assert records[0]["extra"]["error_type"] == "RuntimeError"
    assert "Scheduler" in records[0]["message"]


async def _get_health(app: Any) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/health")


@pytest.mark.asyncio
async def test_health_returns_200_when_polling_and_scheduler_are_both_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        assert not main.app.state.polling_task.done()
        assert not main.app.state.scheduler_task.done()
        response = await _get_health(main.app)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_health_returns_503_naming_the_scheduler_when_only_it_died(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation: ``/health`` looks at the polling task only."""
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        scheduler_loop=_finish_immediately,
    )

    async with main.lifespan(main.app):
        await main.app.state.scheduler_task
        assert not main.app.state.polling_task.done()
        response = await _get_health(main.app)

    assert response.status_code == 503
    assert response.json() == {"status": "scheduler stopped"}


# --- PAB-069 AC11: cleanup after a failed startup ---------------------------


class _CleanupProbe:
    """Records which cleanup steps ran, optionally failing one of them."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        bot: Bot,
        failing: str | None = None,
        *,
        start_polling: StartPolling | None = None,
        stop_polling: StartPolling | None = None,
    ) -> None:
        self.events: list[str] = []
        self.storage = _patch_orchestration_factories(monkeypatch, bot=bot)
        self.failing = failing
        self._wrap(BrowserWbAccessProvider, "aclose", "close_wb_access", monkeypatch)
        self._wrap(
            BrowserOzonAccessProvider, "aclose", "close_ozon_access", monkeypatch
        )
        self._wrap(OzonSession, "aclose", "close_ozon_session", monkeypatch)
        self._wrap(bot.session, "close", "close_bot_session")
        self._wrap(httpx.AsyncClient, "aclose", "close_http_client", monkeypatch)
        self._wrap(self.storage, "close", "close_storage", monkeypatch)

        def create_dispatcher_with_close_probe(
            storage: RedisStorage, *args: Any
        ) -> Dispatcher:
            dispatcher = _build_bare_dispatcher(
                storage, start_polling=start_polling, stop_polling=stop_polling
            )
            self._wrap(
                dispatcher.fsm.events_isolation, "close", "close_event_isolation"
            )
            return dispatcher

        monkeypatch.setattr(
            main, "create_dispatcher", create_dispatcher_with_close_probe
        )

        async def fake_dispose_engine() -> None:
            self._record("dispose_engine")

        monkeypatch.setattr(main, "dispose_engine", fake_dispose_engine)
        self._monkeypatch = monkeypatch

    def _record(self, name: str) -> None:
        self.events.append(name)
        if name == self.failing:
            raise OSError(f"{name} failed")

    def _wrap(
        self,
        target: Any,
        attr: str,
        name: str,
        monkeypatch: pytest.MonkeyPatch | None = None,
    ) -> None:
        async def replacement(*args: Any, **kwargs: Any) -> None:
            self._record(name)

        if monkeypatch is None:
            # ``bot.session`` is a per-test object: patch the instance.
            setattr(target, attr, replacement)
        else:
            monkeypatch.setattr(target, attr, replacement)


_ALL_CLEANUP_STEPS = [
    "close_wb_access",
    "close_ozon_access",
    "close_bot_session",
    "close_http_client",
    "close_ozon_session",
    "close_storage",
    "close_event_isolation",
    "dispose_engine",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["get_engine", "create_storage"])
async def test_early_startup_disposes_only_an_acquired_engine(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    probe = _CleanupProbe(monkeypatch, build_fake_bot())
    boom = OSError(failure)

    def get_engine() -> object:
        probe.events.append("get_engine")
        if failure == "get_engine":
            raise boom
        return object()

    def create_storage(settings: Settings) -> RedisStorage:
        probe.events.append("create_storage")
        raise boom

    monkeypatch.setattr(main, "get_engine", get_engine)
    monkeypatch.setattr(main, "create_storage", create_storage)

    with pytest.raises(OSError) as exc_info:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when startup fails")

    assert exc_info.value is boom
    expected = ["get_engine"]
    if failure == "create_storage":
        expected += ["create_storage", "dispose_engine"]
    assert probe.events == expected
    assert "Shutdown step failed" not in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_ping", [False, True], ids=["offline", "cancelled"])
async def test_redis_ping_abort_preserves_its_outcome_even_if_storage_close_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cancel_ping: bool,
) -> None:
    probe = _CleanupProbe(monkeypatch, build_fake_bot())
    ping_entered = asyncio.Event()
    ping_failure = ConnectionError("simulated Redis ping failure")
    close_marker = "synthetic-redis-secret-in-close-error"

    async def ping() -> bool:
        probe.events.append("ping")
        ping_entered.set()
        if cancel_ping:
            await asyncio.Event().wait()
        raise ping_failure

    async def failing_close() -> None:
        probe.events.append("close_storage")
        raise OSError(close_marker)

    def unexpected_http(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        pytest.fail("HTTP client must not be created after Redis ping aborts")

    async def enter_lifespan() -> None:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield after Redis ping aborts")

    monkeypatch.setattr(probe.storage.redis, "ping", ping)
    monkeypatch.setattr(probe.storage, "close", failing_close)
    monkeypatch.setattr(httpx, "AsyncClient", unexpected_http)

    if cancel_ping:
        task = asyncio.create_task(enter_lifespan())
        try:
            async with asyncio.timeout(2):
                await ping_entered.wait()
        finally:
            task.cancel("startup interrupted")
            with pytest.raises(asyncio.CancelledError, match="startup interrupted"):
                await task
        assert task.cancelled()
    else:
        with pytest.raises(RuntimeError, match=r"^Redis is not reachable$") as err:
            await enter_lifespan()
        assert err.value.__cause__ is ping_failure

    assert probe.events == ["ping", "close_storage", "dispose_engine"]
    stderr = capsys.readouterr().err
    assert stderr.count("Shutdown step failed: close_storage") == 1
    assert "OSError" in stderr
    assert close_marker not in stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_step", _ALL_CLEANUP_STEPS)
async def test_failed_startup_runs_every_cleanup_step_even_if_one_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failing_step: str,
) -> None:
    """AC11 (а)/(в). Mutation: remove the per-step isolation in
    ``_run_steps`` -- the failing step would skip the rest and replace the
    original ``boom`` with its own ``OSError``."""
    boom = RuntimeError("configure_bot_profile boom")

    async def failing_profile(bot: Bot) -> None:
        raise boom

    probe = _CleanupProbe(monkeypatch, build_fake_bot(), failing=failing_step)
    monkeypatch.setattr(main, "configure_bot_profile", failing_profile)

    with pytest.raises(RuntimeError) as exc_info:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when startup fails")

    assert exc_info.value is boom
    assert probe.events == _ALL_CLEANUP_STEPS
    err = capsys.readouterr().err
    assert err.count("Shutdown step failed") == 1
    assert f"Shutdown step failed: {failing_step}" in err


@pytest.mark.asyncio
async def test_cancellation_during_bot_profile_setup_closes_everything_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC11 (б). Mutation: ``except Exception`` instead of ``BaseException`` in
    ``lifespan`` -- the ``Bot`` session (and the rest) would stay open."""

    async def cancelled_profile(bot: Bot) -> None:
        raise asyncio.CancelledError

    probe = _CleanupProbe(monkeypatch, build_fake_bot())
    monkeypatch.setattr(main, "configure_bot_profile", cancelled_profile)

    with pytest.raises(asyncio.CancelledError):
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when startup is cancelled")

    assert probe.events == _ALL_CLEANUP_STEPS


@pytest.mark.asyncio
async def test_http_client_constructor_failure_cleans_up_without_touching_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC11 (г). Mutation: drop the ``is not None`` guards in
    ``_cleanup_failed_startup`` -- the cleanup would call ``aclose`` / close
    the session of an object that was never created; that shows up as a logged
    failed step."""
    boom = RuntimeError("AsyncClient boom")

    def failing_client(*args: Any, **kwargs: Any) -> Any:
        raise boom

    bot_factory_calls: list[None] = []
    probe = _CleanupProbe(monkeypatch, build_fake_bot())
    monkeypatch.setattr(httpx, "AsyncClient", failing_client)
    monkeypatch.setattr(
        main, "create_bot", lambda _settings: bot_factory_calls.append(None)
    )

    with pytest.raises(RuntimeError) as exc_info:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when startup fails")

    assert exc_info.value is boom
    assert bot_factory_calls == []
    assert probe.events == ["close_storage", "dispose_engine"]
    assert "Shutdown step failed" not in capsys.readouterr().err


# --- PAB-078: a dead background task ends the process (Р1-Р7; AC1-AC7) -----

_REAL_REQUEST_PROCESS_TERMINATION = main._request_process_termination


class _TerminationSpy:
    """Recording stand-in for the ``_request_process_termination`` seam.

    ``critical_at_call`` holds, for every call, how many CRITICAL records
    already existed at that moment (the record must precede the request).
    """

    def __init__(self) -> None:
        self.calls = 0
        self.critical_at_call: list[int] = []
        self.records: list[Record] = []

    def __call__(self) -> None:
        self.calls += 1
        self.critical_at_call.append(_count_level(self.records, "CRITICAL"))


def _count_level(records: list[Record], level: str) -> int:
    return len(_of_level(records, level))


def _of_level(records: list[Record], level: str) -> list[Record]:
    return [r for r in records if r["level"].name == level]


@pytest.fixture(autouse=True)
def termination_spy(monkeypatch: pytest.MonkeyPatch) -> _TerminationSpy:
    """Replace the SIGTERM seam for EVERY test of this module (AC8).

    Only the AC7 test puts the real function back; any other test reaching it
    would kill the test runner without a report.
    """
    spy = _TerminationSpy()
    monkeypatch.setattr(main, "_request_process_termination", spy)
    return spy


@contextlib.asynccontextmanager
async def _lifespan_watched(spy: _TerminationSpy) -> AsyncIterator[list[Record]]:
    """Install the sink after setup_logging removes handlers, before the tasks run."""
    from loguru import logger

    cm = main.lifespan(main.app)
    await cm.__aenter__()
    records, sink_id = _capture_records("ERROR")
    spy.records = records
    try:
        yield records
    finally:
        try:
            await cm.__aexit__(None, None, None)
        finally:
            logger.remove(sink_id)


def _background_behaviour(
    outcome: str, marker: str, gate: asyncio.Event | None = None
) -> StartPolling:
    """A task body that dies with ``outcome`` (``failed``/``returned``/
    ``cancelled``; the last one waits to be cancelled by the test)."""

    async def run(*args: Any, **kwargs: Any) -> None:
        if gate is not None:
            await gate.wait()
        if outcome == "failed":
            raise RuntimeError(marker)
        if outcome == "returned":
            return
        await asyncio.Event().wait()

    return run


class _CellResult(NamedTuple):
    records: list[Record]
    stop_polling_calls: list[None]


_OUTCOMES = ("failed", "returned", "cancelled")
_CELLS = [
    (which, outcome) for which in ("Polling", "Scheduler") for outcome in _OUTCOMES
]
_MARKER = "death-marker-7731"


def _alive_polling() -> tuple[StartPolling, StartPolling, list[None]]:
    release = asyncio.Event()
    stop_calls: list[None] = []

    async def start_polling(*args: Any, **kwargs: Any) -> None:
        await release.wait()

    async def stop_polling(*args: Any, **kwargs: Any) -> None:
        stop_calls.append(None)
        release.set()

    return start_polling, stop_polling, stop_calls


async def _run_cell(
    monkeypatch: pytest.MonkeyPatch, spy: _TerminationSpy, which: str, outcome: str
) -> _CellResult:
    """One task dies with ``outcome`` before ``lifespan`` exits; the other lives."""
    start_polling, stop_polling, stop_calls = _alive_polling()
    scheduler_loop: StartPolling | None = None
    if which == "Polling":
        start_polling = _background_behaviour(outcome, _MARKER)
    else:
        scheduler_loop = _background_behaviour(outcome, _MARKER)
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        scheduler_loop=scheduler_loop,
    )
    async with _lifespan_watched(spy) as records:
        task = (
            main.app.state.polling_task
            if which == "Polling"
            else main.app.state.scheduler_task
        )
        if outcome == "cancelled":
            task.cancel()
        await asyncio.wait({task})
    return _CellResult(records, stop_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(("which", "outcome"), _CELLS)
async def test_dead_background_task_requests_process_termination_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
    termination_spy: _TerminationSpy,
    which: str,
    outcome: str,
) -> None:
    """Mutations: drop the second ``add_done_callback`` of either task; treat
    only an exception as death (``returned``/``cancelled`` ignored)."""
    await _run_cell(monkeypatch, termination_spy, which, outcome)

    assert termination_spy.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("which", "outcome"), _CELLS)
async def test_death_is_logged_critical_with_task_and_outcome_before_the_request(
    monkeypatch: pytest.MonkeyPatch,
    termination_spy: _TerminationSpy,
    which: str,
    outcome: str,
) -> None:
    """Mutations: wrong ``label`` or ``outcome`` branch; log after the request
    instead of before it; log at another level."""
    result = await _run_cell(monkeypatch, termination_spy, which, outcome)

    critical = _of_level(result.records, "CRITICAL")
    assert len(critical) == 1
    assert critical[0]["extra"]["background_task"] == which
    assert critical[0]["extra"]["outcome"] == outcome
    assert termination_spy.critical_at_call == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["Polling", "Scheduler"])
async def test_failed_death_keeps_exception_text_out_of_critical_but_in_the_error(
    monkeypatch: pytest.MonkeyPatch, termination_spy: _TerminationSpy, which: str
) -> None:
    """Mutation: put ``exc`` into the CRITICAL message or ``extra``; remove or
    duplicate the existing ERROR record."""
    result = await _run_cell(monkeypatch, termination_spy, which, "failed")

    errors = _of_level(result.records, "ERROR")
    assert len(errors) == 1
    assert errors[0]["extra"]["error_type"] == "RuntimeError"
    assert _MARKER in errors[0]["message"]  # positive control of the channel
    critical = _of_level(result.records, "CRITICAL")[0]
    assert _MARKER not in critical["message"]
    assert _MARKER not in repr(critical["extra"])


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["Polling", "Scheduler"])
async def test_both_tasks_dead_requests_once_and_names_the_first_to_die(
    monkeypatch: pytest.MonkeyPatch, termination_spy: _TerminationSpy, first: str
) -> None:
    """Mutations: drop the ``_requested`` guard (two calls); report the last
    task; hard-code the label. The second task is held until the first one is
    observed done, so the order is not a scheduling accident."""
    gate = asyncio.Event()
    first_body = _background_behaviour("failed", _MARKER)
    second_body = _background_behaviour("returned", _MARKER, gate)
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=first_body if first == "Polling" else second_body,
        scheduler_loop=first_body if first == "Scheduler" else second_body,
    )
    async with _lifespan_watched(termination_spy) as records:
        first_task = (
            main.app.state.polling_task
            if first == "Polling"
            else main.app.state.scheduler_task
        )
        second_task = (
            main.app.state.scheduler_task
            if first == "Polling"
            else main.app.state.polling_task
        )
        await asyncio.wait({first_task})
        gate.set()
        await asyncio.wait({second_task})

    critical = _of_level(records, "CRITICAL")
    assert termination_spy.calls == 1
    assert len(critical) == 1
    assert critical[0]["extra"]["background_task"] == first
    assert critical[0]["extra"]["outcome"] == "failed"


@pytest.mark.asyncio
async def test_clean_shutdown_with_both_tasks_alive_requests_nothing(
    monkeypatch: pytest.MonkeyPatch, termination_spy: _TerminationSpy
) -> None:
    """Mutation: do not set ``watch.stopping`` before ``_shutdown`` -- polling
    returns after ``stop_polling`` and the scheduler after ``stop_event``."""
    start_polling, stop_polling, _ = _alive_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )
    async with _lifespan_watched(termination_spy) as records:
        assert not main.app.state.polling_task.done()
        assert not main.app.state.scheduler_task.done()

    assert main.app.state.polling_task.done()
    assert main.app.state.scheduler_task.done()
    assert termination_spy.calls == 0
    assert _count_level(records, "CRITICAL") == 0


@pytest.mark.asyncio
async def test_scheduler_exception_after_stop_event_requests_nothing(
    monkeypatch: pytest.MonkeyPatch, termination_spy: _TerminationSpy
) -> None:
    """Mutation: same as above (flag not set before ``_shutdown``); the
    existing ERROR record must stay."""

    async def failing_after_stop(*args: Any, **kwargs: Any) -> None:
        await kwargs["stop_event"].wait()
        raise RuntimeError(_MARKER)

    start_polling, stop_polling, _ = _alive_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        scheduler_loop=failing_after_stop,
    )
    async with _lifespan_watched(termination_spy) as records:
        pass

    assert termination_spy.calls == 0
    assert _count_level(records, "CRITICAL") == 0
    errors = _of_level(records, "ERROR")
    assert len(errors) == 1
    assert errors[0]["extra"]["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_scheduler_cancelled_by_the_stop_timeout_requests_nothing(
    monkeypatch: pytest.MonkeyPatch, termination_spy: _TerminationSpy
) -> None:
    """Mutation: flag set only after ``_shutdown`` returns -- the timeout
    cancel would count as a death."""
    monkeypatch.setattr(main, "_SCHEDULER_STOP_TIMEOUT_SECONDS", 0.05)
    start_polling, stop_polling, _ = _alive_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        scheduler_loop=_background_behaviour("cancelled", _MARKER),
    )
    async with _lifespan_watched(termination_spy) as records:
        pass

    assert main.app.state.scheduler_task.cancelled()
    assert termination_spy.calls == 0
    assert _count_level(records, "CRITICAL") == 0


@pytest.mark.asyncio
async def test_two_lifespan_passes_each_request_termination_once(
    monkeypatch: pytest.MonkeyPatch, termination_spy: _TerminationSpy
) -> None:
    """Mutation: keep ``_requested``/``stopping`` at module level -- the second
    pass would stay silent."""
    for expected_calls in (1, 2):
        _patch_orchestration_factories(
            monkeypatch,
            bot=build_fake_bot(),
            start_polling=_background_behaviour("returned", _MARKER),
        )
        async with _lifespan_watched(termination_spy):
            await asyncio.wait({main.app.state.polling_task})
        assert termination_spy.calls == expected_calls


@pytest.mark.asyncio
async def test_exit_after_a_termination_request_runs_the_ordinary_shutdown(
    monkeypatch: pytest.MonkeyPatch,
    termination_spy: _TerminationSpy,
    created_http_clients: list[httpx.AsyncClient],
) -> None:
    """Mutation: skip or short-circuit ``_shutdown`` after a request; cancel the
    scheduler instead of signalling ``stop_event``."""
    stop_calls: list[None] = []

    async def stop_polling(*args: Any, **kwargs: Any) -> None:
        stop_calls.append(None)

    loop_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    bot = build_fake_bot()
    storage = _patch_orchestration_factories(
        monkeypatch,
        bot=bot,
        start_polling=_background_behaviour("returned", _MARKER),
        stop_polling=stop_polling,
        loop_calls=loop_calls,
    )
    dispose_calls: list[None] = []

    async def fake_dispose_engine() -> None:
        dispose_calls.append(None)

    monkeypatch.setattr(main, "dispose_engine", fake_dispose_engine)

    async with _lifespan_watched(termination_spy):
        await asyncio.wait({main.app.state.polling_task})
        assert termination_spy.calls == 1
        stop_event = loop_calls[0][1]["stop_event"]
        assert not stop_event.is_set()

    assert stop_calls == []
    assert stop_event.is_set()
    assert main.app.state.scheduler_task.done()
    assert not main.app.state.scheduler_task.cancelled()
    assert bot.session.closed is True  # type: ignore[attr-defined]
    assert created_http_clients[0].is_closed is True
    assert cast(_FakeRedisClient, storage.redis).aclose_calls == 1
    assert dispose_calls == [None]


@pytest.mark.asyncio
async def test_rejected_scheduler_task_leaves_polling_finished_before_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    termination_spy: _TerminationSpy,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stop_requested = asyncio.Event()
    polling_may_finish = asyncio.Event()
    polling_tasks: list[asyncio.Task[None]] = []
    boom = RuntimeError("scheduler task rejected")

    async def poll() -> None:
        probe.events.append("polling_started")
        await stop_requested.wait()
        await polling_may_finish.wait()
        probe.events.append("polling_finished")

    async def stop_polling() -> None:
        probe.events.append("stop_polling")
        stop_requested.set()

    async def scheduler() -> None:
        pytest.fail("rejected scheduler must not run")

    rejected: list[Coroutine[object, object, None]] = []
    polling_coro: Coroutine[object, object, None] | None = None

    def start_polling(*args: Any, **kwargs: Any) -> Coroutine[object, object, None]:
        nonlocal polling_coro
        polling_coro = poll()
        return polling_coro

    def price_check_loop(*args: Any, **kwargs: Any) -> Coroutine[object, object, None]:
        coro = scheduler()
        rejected.append(coro)
        return coro

    probe = _CleanupProbe(
        monkeypatch,
        build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )
    create_task = asyncio.create_task

    def create_or_reject_task(
        coro: Coroutine[object, object, None], **kwargs: Any
    ) -> asyncio.Task[None]:
        if rejected and coro is rejected[0]:
            raise boom
        if coro is polling_coro:
            task = asyncio.eager_task_factory(asyncio.get_running_loop(), coro)
            polling_tasks.append(task)
            return task
        return create_task(coro, **kwargs)

    monkeypatch.setattr(asyncio, "create_task", create_or_reject_task)
    monkeypatch.setattr(main, "price_check_loop", price_check_loop)

    async def enter_lifespan() -> None:
        with pytest.raises(RuntimeError) as exc_info:
            async with main.lifespan(main.app):
                pytest.fail("lifespan must not yield when startup fails")
        assert exc_info.value is boom

    startup_task = create_task(enter_lifespan())
    try:
        try:
            async with asyncio.timeout(2):
                await stop_requested.wait()
            assert probe.events == ["polling_started", "stop_polling"]
            assert not startup_task.done()
        finally:
            stop_requested.set()
            polling_may_finish.set()
            await startup_task

        assert len(polling_tasks) == 1
        assert polling_tasks[0].done()
        assert not polling_tasks[0].cancelled()
        assert probe.events == [
            "polling_started",
            "stop_polling",
            "polling_finished",
            *_ALL_CLEANUP_STEPS,
        ]
        assert len(rejected) == 1
        assert getcoroutinestate(rejected[0]) == CORO_CLOSED
    finally:
        for coro in rejected:
            coro.close()
        for task in polling_tasks:
            await task

    assert termination_spy.calls == 0
    assert "Shutdown step failed" not in capsys.readouterr().err


@pytest.mark.asyncio
async def test_real_termination_seam_delivers_exactly_one_sigterm_to_this_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC7: the only test that sends a real signal. A Python-level handler runs
    after control returns to the event loop, hence the single yield. Mutations:
    another signal number; a second ``os.kill``; no signal at all."""
    monkeypatch.setattr(
        main, "_request_process_termination", _REAL_REQUEST_PROCESS_TERMINATION
    )
    received: list[int] = []

    def handler(signum: int, frame: object) -> None:
        received.append(signum)

    previous = signal.signal(signal.SIGTERM, handler)
    try:
        assert received == []
        # Positive control of the channel: a direct kill reaches the handler.
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0)
        assert received == [signal.SIGTERM]
        received.clear()

        main._request_process_termination()
        await asyncio.sleep(0)

        assert received == [signal.SIGTERM]
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert signal.getsignal(signal.SIGTERM) is previous


# --- PAB-082: Telegram is checked once before any background task ----------

_TELEGRAM_FAILURES: list[Callable[[], Exception]] = [
    lambda: TelegramUnauthorizedError(method=GetMe(), message="Unauthorized"),
    lambda: TelegramNetworkError(method=GetMe(), message="connection refused"),
    lambda: TimeoutError("getMe timed out"),
]
_TELEGRAM_FAILURE_IDS = ["unauthorized", "network", "timeout"]


_STARTUP_FAILURE_PREFIX = "^Telegram is not available at startup: "


class _FailedTelegramStartup(NamedTuple):
    raised: RuntimeError
    injected: Exception
    records: list[Record]
    bot: Bot
    redis: _FakeRedisClient
    http_clients: list[httpx.AsyncClient]
    dispose_calls: list[None]
    polling_calls: list[None]
    scheduler_calls: list[tuple[tuple[Any, ...], dict[str, Any]]]
    dispatcher_calls: list[tuple[Any, ...]]


async def _fail_startup_at_get_me(
    monkeypatch: pytest.MonkeyPatch,
    created_http_clients: list[httpx.AsyncClient],
    spy: _TerminationSpy,
    failure: Callable[[], Exception],
    token: str = "1:test-token",
) -> _FailedTelegramStartup:
    """Keep the sink installed: startup fails before lifespan yields."""
    from loguru import logger

    injected = failure()

    async def responder(method: TelegramMethod[Any]) -> Any:
        if isinstance(method, GetMe):
            raise injected
        return True

    polling_calls: list[None] = []
    scheduler_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    dispatcher_calls: list[tuple[Any, ...]] = []
    redis = _FakeRedisClient()
    dispose_calls: list[None] = []

    async def start_polling(*args: Any, **kwargs: Any) -> None:
        polling_calls.append(None)

    async def fake_dispose_engine() -> None:
        dispose_calls.append(None)

    bot = build_fake_bot(token=token, responder=responder, preset_me=False)
    _patch_orchestration_factories(
        monkeypatch,
        bot=bot,
        start_polling=start_polling,
        redis_client=redis,
        dispatcher_calls=dispatcher_calls,
        loop_calls=scheduler_calls,
    )
    monkeypatch.setattr(main, "dispose_engine", fake_dispose_engine)
    monkeypatch.setattr(main, "setup_logging", lambda **_kwargs: None)
    for name in ("polling_task", "scheduler_task"):
        with contextlib.suppress(AttributeError, KeyError):
            delattr(main.app.state, name)

    records, sink_id = _capture_records("ERROR")
    spy.records = records
    try:
        # Only the expected class: ``pytest.fail`` (a ``BaseException``
        # descendant) must propagate instead of being swallowed here.
        with pytest.raises(RuntimeError, match=_STARTUP_FAILURE_PREFIX) as exc_info:
            async with main.lifespan(main.app):
                pytest.fail("lifespan must not yield when getMe fails")
    finally:
        logger.remove(sink_id)
    # Let any (wrongly) created task run its first step before the caller looks.
    await asyncio.sleep(0)
    return _FailedTelegramStartup(
        exc_info.value,
        injected,
        records,
        bot,
        redis,
        created_http_clients,
        dispose_calls,
        polling_calls,
        scheduler_calls,
        dispatcher_calls,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", _TELEGRAM_FAILURES, ids=_TELEGRAM_FAILURE_IDS)
async def test_get_me_failure_reaches_the_caller_as_a_class_only_error_without_cause(
    monkeypatch: pytest.MonkeyPatch,
    created_http_clients: list[httpx.AsyncClient],
    termination_spy: _TerminationSpy,
    failure: Callable[[], Exception],
) -> None:
    result = await _fail_startup_at_get_me(
        monkeypatch, created_http_clients, termination_spy, failure
    )

    name = type(result.injected).__name__
    assert type(result.raised) is RuntimeError
    assert str(result.raised) == f"Telegram is not available at startup: {name}"
    assert result.raised.__cause__ is None
    assert result.raised.__suppress_context__ is True
    # Positive control: the failure really came from the session.
    assert result.raised.__context__ is result.injected


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", _TELEGRAM_FAILURES, ids=_TELEGRAM_FAILURE_IDS)
async def test_get_me_failure_starts_no_task_no_dispatcher_and_no_profile_request(
    monkeypatch: pytest.MonkeyPatch,
    created_http_clients: list[httpx.AsyncClient],
    termination_spy: _TerminationSpy,
    failure: Callable[[], Exception],
) -> None:
    result = await _fail_startup_at_get_me(
        monkeypatch, created_http_clients, termination_spy, failure
    )

    # The only request ever sent is the check itself (positive control: the
    # failure really came from the session), so no profile call followed it.
    assert [type(m) for m in result.bot.session.requests] == [GetMe]  # type: ignore[attr-defined]
    assert result.polling_calls == []
    assert result.scheduler_calls == []
    assert result.dispatcher_calls == []
    assert not hasattr(main.app.state, "polling_task")
    assert not hasattr(main.app.state, "scheduler_task")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", _TELEGRAM_FAILURES, ids=_TELEGRAM_FAILURE_IDS)
async def test_get_me_failure_releases_bot_session_http_client_storage_and_engine(
    monkeypatch: pytest.MonkeyPatch,
    created_http_clients: list[httpx.AsyncClient],
    termination_spy: _TerminationSpy,
    failure: Callable[[], Exception],
) -> None:
    result = await _fail_startup_at_get_me(
        monkeypatch, created_http_clients, termination_spy, failure
    )

    assert result.bot.session.closed is True  # type: ignore[attr-defined]
    assert len(result.http_clients) == 1
    assert result.http_clients[0].is_closed is True
    assert result.redis.aclose_calls == 1
    assert len(result.dispose_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", _TELEGRAM_FAILURES, ids=_TELEGRAM_FAILURE_IDS)
async def test_get_me_failure_requests_no_termination_and_logs_no_critical(
    monkeypatch: pytest.MonkeyPatch,
    created_http_clients: list[httpx.AsyncClient],
    termination_spy: _TerminationSpy,
    failure: Callable[[], Exception],
) -> None:
    result = await _fail_startup_at_get_me(
        monkeypatch, created_http_clients, termination_spy, failure
    )

    assert termination_spy.calls == 0
    assert _count_level(result.records, "CRITICAL") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", _TELEGRAM_FAILURES, ids=_TELEGRAM_FAILURE_IDS)
async def test_get_me_failure_logs_one_error_with_text_once_and_no_exception_object(
    monkeypatch: pytest.MonkeyPatch,
    created_http_clients: list[httpx.AsyncClient],
    termination_spy: _TerminationSpy,
    failure: Callable[[], Exception],
) -> None:
    result = await _fail_startup_at_get_me(
        monkeypatch, created_http_clients, termination_spy, failure
    )

    errors = _of_level(result.records, "ERROR")
    assert len(errors) == 1
    assert errors[0]["extra"]["error_type"] == type(result.injected).__name__
    assert "Telegram is not available at startup" in errors[0]["message"]
    # Nothing else of ERROR or higher: cleanup steps all succeeded.
    assert len(result.records) == 1
    extra = errors[0]["extra"]
    assert not [v for v in extra.values() if isinstance(v, BaseException)]
    # What the sink format prints is ``{message}`` plus ``{extra}``.
    printed = errors[0]["message"] + str(extra)
    assert printed.count(str(result.injected)) == 1


@pytest.mark.asyncio
async def test_successful_start_sends_get_me_first_and_exactly_once_with_real_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3: with the REAL ``Dispatcher.start_polling`` and ``preset_me=False``
    the whole startup issues one ``GetMe``: the check in ``lifespan``; polling
    reuses the answer cached by ``Bot.me()`` instead of asking again.
    """
    got_updates = asyncio.Event()

    async def responder(method: TelegramMethod[Any]) -> Any:
        if isinstance(method, GetMe):
            return FAKE_BOT_USER
        if isinstance(method, GetUpdates):
            got_updates.set()
            # Yield so the real polling loop does not starve the event loop.
            await asyncio.sleep(0)
            return []
        return True

    bot = build_fake_bot(responder=responder, preset_me=False)
    _patch_orchestration_factories(monkeypatch, bot=bot)

    async with main.lifespan(main.app):
        await asyncio.wait_for(got_updates.wait(), timeout=5)

    types = [type(m) for m in bot.session.requests]  # type: ignore[attr-defined]
    assert types[0] is GetMe
    assert types.count(GetMe) == 1
    # Positive controls: the profile and the real polling loop did run.
    assert SetMyCommands in types
    assert GetUpdates in types


@pytest.mark.asyncio
async def test_get_me_failure_text_with_braces_is_logged_verbatim(
    monkeypatch: pytest.MonkeyPatch,
    created_http_clients: list[httpx.AsyncClient],
    termination_spy: _TerminationSpy,
) -> None:
    """Braces in external text must not be read as format fields."""
    result = await _fail_startup_at_get_me(
        monkeypatch,
        created_http_clients,
        termination_spy,
        lambda: TimeoutError("bad {x} {0} {}"),
    )

    errors = _of_level(result.records, "ERROR")
    assert len(errors) == 1
    assert (
        errors[0]["message"] == "Telegram is not available at startup: bad {x} {0} {}"
    )


@pytest.mark.asyncio
async def test_get_me_failure_with_empty_token_secret_keeps_the_text_intact() -> None:
    """An empty secret part must skip the cut: ``str.replace("", ...)`` would
    insert the mask between every character of the text.
    """
    from loguru import logger

    async def me() -> None:
        raise TimeoutError("connection refused")

    stub = cast(Bot, SimpleNamespace(token="12345:", me=me))
    records, sink_id = _capture_records("ERROR")
    try:
        with pytest.raises(RuntimeError, match=_STARTUP_FAILURE_PREFIX):
            await main._ensure_telegram_available(stub)
    finally:
        logger.remove(sink_id)

    assert [r["message"] for r in records] == [
        "Telegram is not available at startup: connection refused"
    ]


@pytest.mark.asyncio
async def test_broken_http_answer_leaks_no_token_secret_through_any_channel(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    created_http_clients: list[httpx.AsyncClient],
    termination_spy: _TerminationSpy,
) -> None:
    """AC4 (b). A broken HTTP answer makes ``aiogram`` raise
    ``TelegramNetworkError`` from a real ``aiohttp.ClientResponseError`` whose
    ``request_info.real_url`` is ``.../bot<token>/getMe``. The secret part of
    the token must reach neither the log nor the traceback uvicorn prints.
    """
    import logging

    from loguru import logger

    marker = "secret-part-marker-pab082"
    token = f"7:{marker}"
    url = URL(f"https://api.telegram.org/bot{token}/getMe")
    cause = aiohttp.ClientResponseError(
        aiohttp.RequestInfo(
            url=url,
            method="POST",
            headers=CIMultiDictProxy(CIMultiDict()),
            real_url=url,
        ),
        (),
        status=200,
        message="Attempt to decode JSON with unexpected mimetype",
    )
    injected = TelegramNetworkError(
        method=GetMe(), message=f"{type(cause).__name__}: {cause}"
    )
    injected.__cause__ = cause

    async def responder(method: TelegramMethod[Any]) -> Any:
        raise injected

    bot = build_fake_bot(token=token, responder=responder, preset_me=False)
    _patch_orchestration_factories(
        monkeypatch, bot=bot, settings=_make_orchestration_settings(bot_token=token)
    )

    # The real ``setup_logging`` runs inside ``lifespan`` and drops every
    # handler, so the capturing sink is added right after each call.
    real_setup = setup_logging
    captured: list[list[Record]] = []
    sink_ids: list[int] = []

    def setup_then_capture(**kwargs: Any) -> None:
        real_setup(**kwargs)
        records, sink_id = _capture_records("DEBUG")
        captured.append(records)
        sink_ids.append(sink_id)

    monkeypatch.setattr(main, "setup_logging", setup_then_capture)

    try:
        with caplog.at_level(logging.DEBUG), pytest.raises(RuntimeError) as exc_info:
            async with main.lifespan(main.app):
                pytest.fail("lifespan must not yield when getMe fails")
    finally:
        for sink_id in sink_ids:
            # The first sink dies with the second ``setup_logging`` call.
            with contextlib.suppress(ValueError):
                logger.remove(sink_id)
    raised = exc_info.value
    # ``lifespan`` calls ``setup_logging`` twice; only the last sink survives.
    logged = captured[-1]

    # Positive controls: the marker is really present in what was injected, the
    # record reached stderr, and only the secret was cut from the text.
    assert marker in "".join(traceback.format_exception(injected))
    err = capsys.readouterr().err
    assert "Telegram is not available at startup" in err
    assert "ClientResponseError" in err
    errors = _of_level(logged, "ERROR")
    assert len(errors) == 1
    assert "ClientResponseError" in errors[0]["message"]
    assert "***" in errors[0]["message"]

    assert marker not in err
    assert marker not in caplog.text
    for record in logged:
        assert marker not in str(record["extra"])
        assert all(marker not in str(v) for v in record["extra"].values())
    assert marker not in "".join(traceback.format_exception(raised))


# --- PAB-083: the token reaches no log channel (AC6) -----------------------

_PAB083_MARKER = "secret-part-marker-pab083"


def _telegram_error_carrying_token(token: str) -> TelegramNetworkError:
    """``TelegramNetworkError`` whose text and ``__cause__`` carry the token URL."""
    url = URL(f"https://api.telegram.org/bot{token}/getUpdates")
    cause = aiohttp.ClientResponseError(
        aiohttp.RequestInfo(
            url=url,
            method="POST",
            headers=CIMultiDictProxy(CIMultiDict()),
            real_url=url,
        ),
        (),
        status=200,
        message="Attempt to decode JSON with unexpected mimetype",
    )
    error = TelegramNetworkError(
        method=GetUpdates(), message=f"{type(cause).__name__}: {cause}"
    )
    error.__cause__ = cause
    return error


@pytest.mark.asyncio
async def test_polling_task_death_record_has_the_token_cut_out_of_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC6 (a): the real ``setup_logging`` runs inside ``lifespan``."""
    token = f"7:{_PAB083_MARKER}"
    injected = _telegram_error_carrying_token(token)

    async def dying_polling(*args: Any, **kwargs: Any) -> None:
        raise injected

    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(token=token),
        start_polling=dying_polling,
        settings=_make_orchestration_settings(bot_token=token),
    )
    async with main.lifespan(main.app):
        await asyncio.wait({main.app.state.polling_task})

    err = capsys.readouterr().err
    # Positive controls: the marker really is in what was raised, the record
    # reached stderr, and only the secret part was replaced.
    assert _PAB083_MARKER in str(injected)
    assert _PAB083_MARKER in str(injected.__cause__)
    assert "Polling task terminated unexpectedly" in err
    assert "bot7:***/getUpdates" in err
    assert _PAB083_MARKER not in err


@pytest.mark.asyncio
async def test_aiogram_failed_to_fetch_updates_record_has_the_token_cut(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC6 (b): the real ``Dispatcher.start_polling`` logs through stdlib
    ``logging`` (aiogram's ``dispatcher`` logger); the interceptor carries the
    record into the redacting sink.
    """
    from loguru import logger

    token = f"7:{_PAB083_MARKER}"
    injected = _telegram_error_carrying_token(token)
    logged = asyncio.Event()

    async def responder(method: TelegramMethod[Any]) -> Any:
        if isinstance(method, GetUpdates):
            raise injected
        if isinstance(method, GetMe):
            return FAKE_BOT_USER
        return True

    def _sink(message: Any) -> None:
        if "Failed to fetch updates" in message.record["message"]:
            logged.set()

    bot = build_fake_bot(token=token, responder=responder, preset_me=False)
    _patch_orchestration_factories(
        monkeypatch, bot=bot, settings=_make_orchestration_settings(bot_token=token)
    )
    cm = main.lifespan(main.app)
    await cm.__aenter__()
    # Added after startup: ``setup_logging`` removes every loguru handler, and
    # the polling task has not had a chance to run yet.
    sink_id = logger.add(_sink, level="ERROR")
    try:
        await asyncio.wait_for(logged.wait(), timeout=5)
    finally:
        try:
            await cm.__aexit__(None, None, None)
        finally:
            logger.remove(sink_id)

    lines = [
        line
        for line in capsys.readouterr().err.splitlines()
        if "Failed to fetch updates" in line
    ]
    assert lines, "positive control: the aiogram record must reach stderr"
    first = lines[0]
    assert " | ERROR    | " in first
    assert "Failed to fetch updates - TelegramNetworkError: " in first
    assert "bot7:***/getUpdates" in first
    assert all(_PAB083_MARKER not in line for line in lines)


@pytest.mark.asyncio
async def test_token_secret_is_registered_before_the_first_request_to_the_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC6 (c): a record written while the session answers ``getMe`` already
    has the secret cut, so the second ``setup_logging`` precedes the request.
    """
    from loguru import logger

    token = f"7:{_PAB083_MARKER}"
    seen: list[type[TelegramMethod[Any]]] = []

    async def responder(method: TelegramMethod[Any]) -> Any:
        seen.append(type(method))
        if isinstance(method, GetMe):
            logger.info(f"probe inside getMe {_PAB083_MARKER}")
            return FAKE_BOT_USER
        return True

    bot = build_fake_bot(token=token, responder=responder, preset_me=False)
    _patch_orchestration_factories(
        monkeypatch, bot=bot, settings=_make_orchestration_settings(bot_token=token)
    )
    async with main.lifespan(main.app):
        pass

    err = capsys.readouterr().err
    assert seen[0] is GetMe  # positive control: the probe ran, and first
    assert "probe inside getMe ***" in err
    assert _PAB083_MARKER not in err


# --- PAB-079: WB access provider wiring (AC8) --------------------------------


class _SpyProvider(StubWbAccess):
    """Refuses every ``get``; records constructor arguments and ``aclose``."""

    def __init__(
        self,
        fetch_token: Callable[[], Awaitable[str]],
        *,
        sink: list[_SpyProvider],
        **kwargs: Any,
    ) -> None:
        super().__init__(WbAccessUnavailable(WbAccessStage.closed, "spy"))
        self.fetch_token = fetch_token
        self.kwargs = kwargs
        self.aclose_calls = 0
        sink.append(self)

    async def aclose(self) -> None:
        self.aclose_calls += 1


class _WbAccessSpy:
    """Replaces ``main.BrowserWbAccessProvider`` and ``main.fetch_wb_token``.

    ``fetch_calls`` records the ``sandbox`` argument of each real-fetcher call
    made through the lambda ``lifespan`` hands to the provider.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.instances: list[_SpyProvider] = []
        self.fetch_calls: list[bool] = []

        async def fake_fetch_wb_token(*, sandbox: bool) -> str:
            self.fetch_calls.append(sandbox)
            return "spy-token"

        monkeypatch.setattr(
            main,
            "BrowserWbAccessProvider",
            functools.partial(_SpyProvider, sink=self.instances),
        )
        monkeypatch.setattr(main, "fetch_wb_token", fake_fetch_wb_token)


@pytest.fixture
def wb_spy(monkeypatch: pytest.MonkeyPatch) -> _WbAccessSpy:
    return _WbAccessSpy(monkeypatch)


# --- PAB-110: Ozon access provider and session wiring (AC10) -----------------


class _SpyOzonProvider(StubOzonAccess):
    """Answers a 404-giving access; records constructor arguments and ``aclose``."""

    def __init__(
        self,
        fetch_access: Callable[[], Awaitable[Any]],
        *,
        sink: list[_SpyOzonProvider],
        **kwargs: Any,
    ) -> None:
        super().__init__()
        self.fetch_access = fetch_access
        self.kwargs = kwargs
        self.aclose_calls = 0
        sink.append(self)

    async def aclose(self) -> None:
        self.aclose_calls += 1


class _SpyOzonSession(FakeOzonSession):
    """A planned session (always 404) that counts its ``aclose`` calls."""

    def __init__(
        self, *, sink: list[_SpyOzonSession], proxy: SocksProxy | None = None
    ) -> None:
        super().__init__(OzonReply(404, None))
        self.proxy = proxy
        self.aclose_calls = 0
        sink.append(self)

    async def aclose(self) -> None:
        self.aclose_calls += 1


class _OzonSpy:
    """Replaces ``main.BrowserOzonAccessProvider``, ``main.OzonSession`` and
    ``main.fetch_ozon_access``; ``fetch_calls`` records the ``sandbox``
    argument of every real-fetcher call made through what ``lifespan`` hands
    to the provider."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.providers: list[_SpyOzonProvider] = []
        self.sessions: list[_SpyOzonSession] = []
        self.fetch_calls: list[bool] = []
        self.fetch_proxies: list[SocksProxy | None] = []

        async def fake_fetch_ozon_access(
            *, sandbox: bool, proxy: SocksProxy | None = None
        ) -> OzonAccess:
            self.fetch_calls.append(sandbox)
            self.fetch_proxies.append(proxy)
            return make_access(1)

        monkeypatch.setattr(
            main,
            "BrowserOzonAccessProvider",
            functools.partial(_SpyOzonProvider, sink=self.providers),
        )
        monkeypatch.setattr(
            main, "OzonSession", functools.partial(_SpyOzonSession, sink=self.sessions)
        )
        monkeypatch.setattr(main, "fetch_ozon_access", fake_fetch_ozon_access)


@pytest.fixture
def ozon_spy(monkeypatch: pytest.MonkeyPatch) -> _OzonSpy:
    return _OzonSpy(monkeypatch)


async def _start_lifespan_only(monkeypatch: pytest.MonkeyPatch) -> None:
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )


@pytest.mark.asyncio
async def test_lifespan_builds_one_ozon_provider_from_ozon_settings_without_fetching(
    monkeypatch: pytest.MonkeyPatch, ozon_spy: _OzonSpy
) -> None:
    """AC10 (а): one provider and one session per process, configured by the
    ``OZON__`` settings (non-default 12 / 234 / 5 / 345 / sandbox on); startup
    starts no browser; the fetcher handed to the provider calls
    ``fetch_ozon_access`` with the sandbox setting."""
    await _start_lifespan_only(monkeypatch)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        assert len(ozon_spy.providers) == 1
        assert len(ozon_spy.sessions) == 1
        assert ozon_spy.fetch_calls == []  # lazy: nothing fetched at startup
        provider = ozon_spy.providers[0]
        assert await provider.fetch_access() == make_access(1)

    assert ozon_spy.fetch_calls == [True]
    assert provider.kwargs == {
        "token_timeout_seconds": 12.0,
        "failure_pause_seconds": 234.0,
        "launch_budget": 5,
        "launch_window_seconds": 345.0,
    }


@pytest.mark.asyncio
async def test_lifespan_closes_the_ozon_provider_and_session_exactly_once_on_exit(
    monkeypatch: pytest.MonkeyPatch, ozon_spy: _OzonSpy
) -> None:
    await _start_lifespan_only(monkeypatch)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        assert ozon_spy.providers[0].aclose_calls == 0
        assert ozon_spy.sessions[0].aclose_calls == 0

    assert ozon_spy.providers[0].aclose_calls == 1
    assert ozon_spy.sessions[0].aclose_calls == 1


@pytest.mark.asyncio
async def test_failed_startup_closes_both_ozon_resources_when_they_were_created(
    monkeypatch: pytest.MonkeyPatch, ozon_spy: _OzonSpy
) -> None:
    boom = RuntimeError("create_bot boom")

    def raising(*args: Any, **kwargs: Any) -> Any:
        raise boom

    _patch_orchestration_factories(monkeypatch, bot=build_fake_bot())
    monkeypatch.setattr(main, "create_bot", raising)

    with pytest.raises(RuntimeError) as exc_info:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when startup fails")

    assert exc_info.value is boom
    assert ozon_spy.providers[0].aclose_calls == 1
    assert ozon_spy.sessions[0].aclose_calls == 1


@pytest.mark.asyncio
async def test_failed_startup_closes_the_session_when_the_ozon_provider_never_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider constructor fails after the session was created: the
    cleanup closes the session (and WB's provider) but has no Ozon provider."""
    boom = RuntimeError("ozon provider boom")

    def failing_provider(*args: Any, **kwargs: Any) -> Any:
        raise boom

    probe = _CleanupProbe(monkeypatch, build_fake_bot())
    monkeypatch.setattr(main, "BrowserOzonAccessProvider", failing_provider)

    with pytest.raises(RuntimeError) as exc_info:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when startup fails")

    assert exc_info.value is boom
    assert probe.events == [
        "close_wb_access",
        "close_http_client",
        "close_ozon_session",
        "close_storage",
        "dispose_engine",
    ]


@pytest.mark.asyncio
async def test_failed_startup_touches_no_ozon_resource_when_the_session_never_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boom = RuntimeError("ozon session boom")

    def failing_session(*args: Any, **kwargs: Any) -> Any:
        raise boom

    probe = _CleanupProbe(monkeypatch, build_fake_bot())
    monkeypatch.setattr(main, "OzonSession", failing_session)

    with pytest.raises(RuntimeError) as exc_info:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when startup fails")

    assert exc_info.value is boom
    assert probe.events == [
        "close_wb_access",
        "close_http_client",
        "close_storage",
        "dispose_engine",
    ]


@pytest.mark.asyncio
async def test_shutdown_goes_on_when_closing_the_ozon_provider_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC10 (в): the step has a bounded budget (shortened to 0.05 s here);
    a provider that never finishes ``aclose`` costs one logged
    ``TimeoutError`` for ``close_ozon_access`` and every other step runs."""
    from loguru import logger

    recorder = _Recorder()
    doubles = _build_shutdown_doubles(recorder, close_ozon_access_hangs=True)
    _patch_generic_shutdown_steps(monkeypatch, recorder, doubles)
    monkeypatch.setattr(main, "_OZON_ACCESS_CLOSE_TIMEOUT_SECONDS", 0.05)
    records: list[Record] = []

    def _sink(message: Message) -> None:
        records.append(message.record)

    sink_id = logger.add(_sink, level="ERROR")
    try:
        await asyncio.wait_for(doubles.shutdown(), timeout=5)
    finally:
        logger.remove(sink_id)

    assert recorder.events == _EXPECTED_ORDER
    assert [r["extra"]["shutdown_step"] for r in records] == ["close_ozon_access"]
    assert records[0]["extra"]["error_type"] == "TimeoutError"


# --- PAB-110 AC10 (б): one browser at a time ----------------------------------


class _Concurrency:
    """Counts how many fake fetches run at once."""

    def __init__(self) -> None:
        self.running = 0
        self.peak = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def work(self) -> None:
        self.running += 1
        self.peak = max(self.peak, self.running)
        self.entered.set()
        try:
            await self.release.wait()
        finally:
            self.running -= 1


@pytest.mark.asyncio
async def test_wb_and_ozon_fetchers_from_lifespan_never_overlap(
    monkeypatch: pytest.MonkeyPatch, wb_spy: _WbAccessSpy, ozon_spy: _OzonSpy
) -> None:
    """The two fetchers handed to the providers share one lock: started
    together, the second does not run until the first has finished."""
    await _start_lifespan_only(monkeypatch)
    gauge = _Concurrency()

    async def slow_wb(*, sandbox: bool) -> str:
        await gauge.work()
        return "wb"

    async def slow_ozon(
        *, sandbox: bool, proxy: SocksProxy | None = None
    ) -> OzonAccess:
        await gauge.work()
        return make_access(1)

    monkeypatch.setattr(main, "fetch_wb_token", slow_wb)
    monkeypatch.setattr(main, "fetch_ozon_access", slow_ozon)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        wb_fetch = wb_spy.instances[0].fetch_token
        ozon_fetch = ozon_spy.providers[0].fetch_access
        tasks = [
            asyncio.ensure_future(wb_fetch()),
            asyncio.ensure_future(ozon_fetch()),
        ]
        await asyncio.wait_for(gauge.entered.wait(), 5)
        for _ in range(10):
            await asyncio.sleep(0)
        assert gauge.running == 1  # the second one waits for the lock
        gauge.release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)

    assert gauge.peak == 1


@pytest.mark.asyncio
async def test_serialized_fetcher_releases_the_lock_when_cancelled() -> None:
    lock = asyncio.Lock()
    gauge = _Concurrency()

    async def fetch() -> str:
        await gauge.work()
        return "done"

    first = asyncio.ensure_future(main._serialized(lock, fetch)())
    await asyncio.wait_for(gauge.entered.wait(), 5)
    assert lock.locked()

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert not lock.locked()
    gauge.release.set()
    assert await asyncio.wait_for(main._serialized(lock, fetch)(), 5) == "done"


@pytest.mark.asyncio
async def test_serialized_fetcher_releases_the_lock_when_the_fetch_fails() -> None:
    lock = asyncio.Lock()

    async def fetch() -> str:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await main._serialized(lock, fetch)()

    assert not lock.locked()


@pytest.mark.asyncio
async def test_serialized_fetcher_returns_the_fetch_result() -> None:
    async def fetch() -> str:
        return "value"

    assert await main._serialized(asyncio.Lock(), fetch)() == "value"


@pytest.mark.asyncio
async def test_lifespan_builds_one_wb_provider_from_wb_settings_without_fetching(
    monkeypatch: pytest.MonkeyPatch, wb_spy: _WbAccessSpy
) -> None:
    """AC8: one provider per process, configured by the ``WB__`` settings
    (non-default values 11 / 222 / 4 / 333 / sandbox on, so a default is
    visible); startup runs no acquisition; the fetcher it receives calls
    ``fetch_wb_token`` with the sandbox setting."""
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        assert len(wb_spy.instances) == 1
        assert wb_spy.fetch_calls == []  # lazy: nothing fetched at startup
        provider = wb_spy.instances[0]
        assert await provider.fetch_token() == "spy-token"

    assert wb_spy.fetch_calls == [True]
    assert provider.kwargs == {
        "token_timeout_seconds": 11.0,
        "failure_pause_seconds": 222.0,
        "launch_budget": 4,
        "launch_window_seconds": 333.0,
    }
    assert len(wb_spy.instances) == 1


@pytest.mark.asyncio
async def test_lifespan_shares_one_factory_bound_to_the_providers(
    monkeypatch: pytest.MonkeyPatch, wb_spy: _WbAccessSpy, ozon_spy: _OzonSpy
) -> None:
    """AC8, PAB-110 AC10: ``create_dispatcher`` and ``PriceService`` get the
    very same factory object; a WB client from it asks the WB provider, an
    Ozon client asks the Ozon provider and sends through the process's
    ``OzonSession`` - each provider is asked by its own marketplace only."""
    dispatcher_calls: list[tuple[Any, ...]] = []
    price_service_kwargs: list[dict[str, Any]] = []

    class _RecordingPriceService:
        def __init__(self, **kwargs: Any) -> None:
            price_service_kwargs.append(kwargs)

    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        dispatcher_calls=dispatcher_calls,
    )
    monkeypatch.setattr(main, "PriceService", _RecordingPriceService)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        factory = dispatcher_calls[0][4]
        assert price_service_kwargs[0]["client_factory"] is factory
        wb_provider = wb_spy.instances[0]
        ozon_provider = ozon_spy.providers[0]
        session = ozon_spy.sessions[0]
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(403))
        ) as http:
            wb_result = await factory(Marketplace.wb, http).get_product_data(1)
            assert (wb_provider.get_calls, ozon_provider.get_calls) == (1, 0)
            ozon_result = await factory(Marketplace.ozon, http).get_product_data(1)
            assert (wb_provider.get_calls, ozon_provider.get_calls) == (1, 1)

    assert wb_result == MarketplaceFetchFailure(
        reason=FetchFailureReason.blocked, detail="WB access unavailable: closed"
    )
    assert ozon_result == MarketplaceFetchFailure(
        reason=FetchFailureReason.not_found, detail="HTTP 404"
    )
    assert len(session.requests) == 1


@pytest.mark.asyncio
async def test_lifespan_closes_the_wb_provider_exactly_once_on_exit(
    monkeypatch: pytest.MonkeyPatch, wb_spy: _WbAccessSpy
) -> None:
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        assert wb_spy.instances[0].aclose_calls == 0

    assert wb_spy.instances[0].aclose_calls == 1


@pytest.mark.asyncio
async def test_failed_startup_closes_the_wb_provider_when_it_was_created(
    monkeypatch: pytest.MonkeyPatch, wb_spy: _WbAccessSpy
) -> None:
    """AC8, after creation: a failure later in startup closes the provider
    (and the exception still reaches the caller)."""
    boom = RuntimeError("create_bot boom")

    def raising(*args: Any, **kwargs: Any) -> Any:
        raise boom

    _patch_orchestration_factories(monkeypatch, bot=build_fake_bot())
    monkeypatch.setattr(main, "create_bot", raising)

    with pytest.raises(RuntimeError) as exc_info:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when startup fails")

    assert exc_info.value is boom
    assert len(wb_spy.instances) == 1
    assert wb_spy.instances[0].aclose_calls == 1


@pytest.mark.asyncio
async def test_failed_startup_does_not_close_a_provider_that_was_never_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC8, before creation: the provider constructor fails, so the cleanup
    closes the HTTP client, storage and engine but has no provider to close
    (no ``close_wb_access`` step, no logged failed step)."""
    boom = RuntimeError("provider boom")

    def failing_provider(*args: Any, **kwargs: Any) -> Any:
        raise boom

    probe = _CleanupProbe(monkeypatch, build_fake_bot())
    monkeypatch.setattr(main, "BrowserWbAccessProvider", failing_provider)

    with pytest.raises(RuntimeError) as exc_info:
        async with main.lifespan(main.app):
            pytest.fail("lifespan must not yield when startup fails")

    assert exc_info.value is boom
    assert probe.events == ["close_http_client", "close_storage", "dispose_engine"]


@pytest.mark.asyncio
async def test_shutdown_goes_on_when_closing_the_wb_provider_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC8: the step has a bounded budget; a provider that never finishes
    ``aclose`` costs one logged ``TimeoutError`` for ``close_wb_access`` and
    the remaining steps still run in order (budget shortened to 0.05 s)."""
    from loguru import logger

    recorder = _Recorder()
    doubles = _build_shutdown_doubles(recorder, close_wb_access_hangs=True)
    _patch_generic_shutdown_steps(monkeypatch, recorder, doubles)
    monkeypatch.setattr(main, "_WB_ACCESS_CLOSE_TIMEOUT_SECONDS", 0.05)
    records: list[Record] = []

    def _sink(message: Message) -> None:
        records.append(message.record)

    sink_id = logger.add(_sink, level="ERROR")
    try:
        await asyncio.wait_for(doubles.shutdown(), timeout=5)
    finally:
        logger.remove(sink_id)

    assert recorder.events == _EXPECTED_ORDER
    assert [r["extra"]["shutdown_step"] for r in records] == ["close_wb_access"]
    assert records[0]["extra"]["error_type"] == "TimeoutError"


def test_shutdown_budgets_are_30_45_5_and_wb_close_10_seconds() -> None:
    """AC8: the earlier budgets are unchanged; the new one is 10 s."""
    assert main._INFLIGHT_UPDATES_TIMEOUT_SECONDS == 30.0
    assert main._SCHEDULER_STOP_TIMEOUT_SECONDS == 45.0
    assert main._SCHEDULER_CANCEL_TIMEOUT_SECONDS == 5.0
    assert main._WB_ACCESS_CLOSE_TIMEOUT_SECONDS == 10.0
    assert main._OZON_ACCESS_CLOSE_TIMEOUT_SECONDS == 10.0
    assert main._POLLING_STOP_TIMEOUT_SECONDS == 5.0


# --- PAB-100: the manual refresher and the display zone reach the bot (AC10) ---


class _RecordingRefresher:
    """Stands in for ``PriceRefresher`` in ``main``: keeps the constructor call."""

    instances: list[_RecordingRefresher]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        type(self).instances.append(self)


@pytest.fixture
def recording_refresher(monkeypatch: pytest.MonkeyPatch) -> type[_RecordingRefresher]:
    class _Local(_RecordingRefresher):
        instances: list[_RecordingRefresher] = []

    monkeypatch.setattr(main, "PriceRefresher", _Local)
    return _Local


def _spy_on_created_dispatchers(
    monkeypatch: pytest.MonkeyPatch, created: list[Dispatcher] | None = None
) -> list[Dispatcher]:
    created = created if created is not None else []
    original: Callable[..., Dispatcher] = vars(main)["create_dispatcher"]

    def spy(*args: Any, **kwargs: Any) -> Dispatcher:
        dispatcher = original(*args, **kwargs)
        created.append(dispatcher)
        return dispatcher

    monkeypatch.setattr(main, "create_dispatcher", spy)
    return created


@pytest.mark.asyncio
async def test_lifespan_gives_the_dispatcher_one_refresher_and_the_display_zone(
    monkeypatch: pytest.MonkeyPatch, recording_refresher: type[_RecordingRefresher]
) -> None:
    settings = _make_orchestration_settings()
    settings.app.DISPLAY_TIMEZONE = ZoneInfo("Asia/Novosibirsk")
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        settings=settings,
    )
    created = _spy_on_created_dispatchers(monkeypatch)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        dispatcher = created[0]
        assert len(recording_refresher.instances) == 1
        assert dispatcher["price_refresher"] is recording_refresher.instances[0]
        assert dispatcher["display_timezone"] == ZoneInfo("Asia/Novosibirsk")


@pytest.mark.asyncio
async def test_lifespan_sets_both_dispatcher_keys_before_polling_starts(
    monkeypatch: pytest.MonkeyPatch, recording_refresher: type[_RecordingRefresher]
) -> None:
    created: list[Dispatcher] = []
    keys_at_start: list[tuple[bool, bool]] = []
    stop = asyncio.Event()

    async def start_polling(*args: Any, **kwargs: Any) -> None:
        dispatcher = created[0]
        keys_at_start.append(
            (
                "price_refresher" in dispatcher.workflow_data,
                "display_timezone" in dispatcher.workflow_data,
            )
        )
        await stop.wait()

    async def stop_polling(*args: Any, **kwargs: Any) -> None:
        stop.set()

    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )
    _spy_on_created_dispatchers(monkeypatch, created)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    assert keys_at_start == [(True, True)]


@pytest.mark.asyncio
async def test_lifespan_uses_the_default_display_zone_when_it_is_not_configured(
    monkeypatch: pytest.MonkeyPatch, recording_refresher: type[_RecordingRefresher]
) -> None:
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )
    created = _spy_on_created_dispatchers(monkeypatch)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        assert created[0]["display_timezone"] == ZoneInfo("Europe/Moscow")


@pytest.mark.asyncio
async def test_lifespan_builds_the_refresher_from_the_settings_and_the_services(
    monkeypatch: pytest.MonkeyPatch, recording_refresher: type[_RecordingRefresher]
) -> None:
    price_services: list[object] = []

    class _RecordingPriceService:
        def __init__(self, **kwargs: Any) -> None:
            price_services.append(self)

    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )
    monkeypatch.setattr(main, "PriceService", _RecordingPriceService)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)

    (refresher,) = recording_refresher.instances
    price_service, sessionmaker, product_repos, user_repos = refresher.args
    assert price_service is price_services[0]
    assert sessionmaker is _SESSION_FACTORY
    assert product_repos is ProductRepository
    assert user_repos is UserRepository
    assert refresher.kwargs["concurrency"] == 3  # MARKETPLACE_CONCURRENCY of the rig
    assert refresher.kwargs["deadline_seconds"] == REFRESH_DEADLINE_SECONDS == 20.0


@pytest.mark.asyncio
async def test_lifespan_gives_the_refresher_a_one_minute_per_user_limiter(
    monkeypatch: pytest.MonkeyPatch, recording_refresher: type[_RecordingRefresher]
) -> None:
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )

    async with main.lifespan(main.app):
        await asyncio.sleep(0)

    limiter = recording_refresher.instances[0].kwargs["limiter"]
    assert isinstance(limiter, RefreshLimiter)
    assert limiter.reserve(1) is None
    assert limiter.reserve(1) == RefreshThrottled(retry_after_seconds=60)
    assert limiter.reserve(2) is None


@pytest.mark.asyncio
async def test_lifespan_builds_a_real_refresher_when_nothing_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
    )
    created = _spy_on_created_dispatchers(monkeypatch)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        assert isinstance(created[0]["price_refresher"], PriceRefresher)


# --- PAB-111 AC5: the Ozon proxy wiring ---------------------------------------

_PROXY_URL = "socks5://wiring-user:wiring-pass@wiring-host.invalid:1080"


@pytest.mark.asyncio
async def test_lifespan_with_proxy_url_gives_one_proxy_object_to_session_and_fetcher(
    monkeypatch: pytest.MonkeyPatch, ozon_spy: _OzonSpy
) -> None:
    """O11, one exit: the session and the browser fetcher get the very same
    object, built once from the configured URL."""
    from_url_calls: list[str] = []
    real_from_url = SocksProxy.from_url

    def counting_from_url(url: str) -> SocksProxy:
        from_url_calls.append(url)
        return real_from_url(url)

    monkeypatch.setattr(SocksProxy, "from_url", staticmethod(counting_from_url))
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        settings=_make_orchestration_settings(ozon_proxy_url=_PROXY_URL),
    )

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        await ozon_spy.providers[0].fetch_access()

    session_proxy = ozon_spy.sessions[0].proxy
    assert isinstance(session_proxy, SocksProxy)
    assert ozon_spy.fetch_proxies == [session_proxy]
    assert ozon_spy.fetch_proxies[0] is session_proxy
    assert from_url_calls == [_PROXY_URL]
    assert str(session_proxy.host) == "wiring-host.invalid"
    assert session_proxy.port == 1080


@pytest.mark.asyncio
async def test_lifespan_without_proxy_url_leaves_session_and_fetcher_without_proxy(
    monkeypatch: pytest.MonkeyPatch, ozon_spy: _OzonSpy
) -> None:
    from_url_calls: list[str] = []

    def counting_from_url(url: str) -> SocksProxy:
        from_url_calls.append(url)
        raise AssertionError("no proxy is configured")

    monkeypatch.setattr(SocksProxy, "from_url", staticmethod(counting_from_url))
    await _start_lifespan_only(monkeypatch)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        await ozon_spy.providers[0].fetch_access()

    assert ozon_spy.sessions[0].proxy is None
    assert ozon_spy.fetch_proxies == [None]
    assert from_url_calls == []


@pytest.mark.asyncio
async def test_lifespan_with_proxy_url_gives_no_proxy_to_wb_or_the_http_client(
    monkeypatch: pytest.MonkeyPatch, wb_spy: _WbAccessSpy, ozon_spy: _OzonSpy
) -> None:
    """The WB fetcher is called as before (its fake takes ``sandbox`` only, so
    a ``proxy`` keyword would raise) and the shared ``httpx`` client is built
    with no proxy-related argument."""
    client_kwargs: list[dict[str, Any]] = []
    real_client = httpx.AsyncClient

    class _RecordingClient(real_client):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            client_kwargs.append(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _RecordingClient)
    start_polling, stop_polling = _controlled_polling()
    _patch_orchestration_factories(
        monkeypatch,
        bot=build_fake_bot(),
        start_polling=start_polling,
        stop_polling=stop_polling,
        settings=_make_orchestration_settings(ozon_proxy_url=_PROXY_URL),
    )

    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        assert await wb_spy.instances[0].fetch_token() == "spy-token"

    assert wb_spy.fetch_calls == [True]
    assert len(client_kwargs) == 1
    assert set(client_kwargs[0]) == {"timeout"}
