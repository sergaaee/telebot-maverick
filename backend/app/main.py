"""FastAPI-бэкенд интерактивного просмотра бэктеста. Запуск: python cli.py serve (из папки backend/)."""
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional
from pathlib import Path

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .auth import COOKIE, LoginLimiter, make_dependency
from .config import Settings, load_settings
from .db import Database, DbError
from .core import backtest
from .data import UI_TIMEFRAMES, DataStore
from .tradfi import presets as tradfi_presets
from .tradfi import views as tradfi_views
from .timing import TimingMiddleware, timings
from .tradfi.autotrade import AutoTrader
from .tradfi.notify import Refused as SignalRefused, TradfiNotifier
from .tradfi.schema import symbol_of
from .tradfi.sync import TradfiSync
from .tradfi.telegram import Telegram, TelegramError
from .candle_sync import CandleSync
from .history_sync import HistorySync
from .jobs import JobManager
from .markets import MarketsCache, MarketsError, ccxt_swap_symbols, normalize_symbol
from .schemas import BacktestParams, MonteCarloRequest, WalkForwardRequest
from . import botconfigs, exporter, portfolio, portfolio_guards, watchdog
from .watchdog import Watchdog
from .monitor import backtest_only_entry, cached_result, evaluate_entry
from .service import ParamError, run_backtest, run_montecarlo
from .walkforward import run_walkforward
from . import manage as manage_mod
from .manage import (ManageError, account_info, auto_off_all, disconnect_account, own_config, remove_config, set_auto, set_paused, panic, set_catchup, set_sizing, test_close, test_open)


def _adapter(request, db, exchange="hyperliquid"):
    """Адаптер биржи ТЕКУЩЕГО пользователя (его подключённый счёт на этой бирже или симуляция)."""
    try:
        return adapter_for(db, request.state.user["id"], manage_mod.exchange_name(exchange))
    except ManageError as e:
        raise HTTPException(e.code, str(e))


def _adapters(request, db):
    return adapters_for(db, request.state.user["id"])


def _gather(fn, items):
    """fn(элемент) для каждого элемента одновременно: запросы к биржам ждут сеть, а не процессор, и по очереди несколько бирж по 1–4 с давали десяток секунд.
    Результаты — в порядке items; fn сама обрабатывает свои ошибки."""
    items = list(items)
    if len(items) < 2:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(len(items), 8)) as pool:
        return list(pool.map(fn, items))
from .trading import adapter_for, adapters_for


class LoginIn(BaseModel):
    login: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class AssetIn(BaseModel):
    symbol: str = Field(min_length=1, max_length=40, description="актив: ETH, ETHUSDT, ETH/USDT или ETH/USDT:USDT")


def create_app(settings: "Settings | None" = None, markets: "MarketsCache | None" = None, runner=None, top_runner=None, sync: "HistorySync | None" = None, candle_sync: "CandleSync | None" = None, tradfi_sync: "TradfiSync | None" = None,
               tradfi_notifier: "TradfiNotifier | None" = None) -> FastAPI:
    """markets, runner и top_runner подменяются в тестах (без обращения к бирже)."""
    s = settings or load_settings()
    store = DataStore(s)
    markets = markets or MarketsCache(lambda: ccxt_swap_symbols(s.exchange))

    def default_runner(symbol, progress):
        backtest.fetch_candles(s.exchange, symbol, s.candle_tf, store.first_signal_ts(), str(s.cache_dir), progress=progress, result=False)

    def default_top_runner(job, progress):
        """Качает окна свечей топ-коинов; сбой по одной монете не останавливает остальные (итог — в job.warning)."""
        windows = job.payload["windows"]
        job.total, failed, count = len(windows), [], 0
        for sym, ws in windows.items():
            try:
                for a, b in ws:
                    count += backtest.fetch_window(s.exchange, sym, s.candle_tf, a, b, str(s.cache_dir),
                                                   progress=lambda n, ts, base=count: progress(base + n, ts))
            except BaseException as e:
                failed.append(f"{sym}: {str(e) or type(e).__name__}")
            job.done += 1
        if failed and len(failed) == len(windows):
            raise RuntimeError("; ".join(failed))
        if failed:
            job.warning = "Не удалось скачать: " + "; ".join(failed)

    def on_done(job):
        if job.kind == "top":
            for sym in job.payload.get("windows", {}):
                try:
                    store.reload_candles(sym)
                except KeyError:
                    pass
        else:
            store.reload_candles(job.symbol)

    def available_fn():
        return markets.symbols()

    jobs = JobManager(runner or default_runner, on_done=on_done, top_runner=top_runner or default_top_runner)
    if sync is None:
        sync = HistorySync(list(s.sources.values()), s.sync_min, enabled=s.sync_enabled, at_minutes=s.sync_at,
                           disabled_reason=None if s.sync_enabled else "выключено: нет TG_API_ID/TG_API_HASH в .env (или HISTORY_SYNC=false)")

    if candle_sync is None:
        def sync_symbols():
            return [x for x in (s.candles_sync_symbols or s.symbols) if x in store.symbols()]

        def fetch_tail(symbol):
            backtest.fetch_candles(s.exchange, symbol, s.candle_tf, store.first_signal_ts(), str(s.cache_dir), result=False)

        candle_sync = CandleSync(sync_symbols, fetch_tail, s.candles_sync_min, enabled=s.candles_sync,
                                 skip_fn=lambda sym: bool(jobs.active(sym, kind="candles")), on_updated=store.refresh_candles,
                                 disabled_reason="выключено (CANDLES_SYNC=false)")

    if tradfi_sync is None:
        tradfi_sync = TradfiSync(s.tradfi_db, lambda: s.oxarchive_key, s.tradfi_sync_instruments, enabled=s.tradfi_sync, l4=s.tradfi_l4, repair_days=s.tradfi_repair_days,
                                 disabled_reason="выключено (TRADFI_SYNC=false или не задан OXARCHIVE_API_KEY)")

    db = Database(s.db_file)
    if tradfi_notifier is None:
        tradfi_notifier = TradfiNotifier(db, store.tradfi, s.defaults, Telegram(lambda: s.signalbot_token or "", base=s.telegram_api), lock_path=str(Path(s.db_file).parent / "tradfi_signals.lock"), max_subs=s.tradfi_signals_max,
                                         auto=AutoTrader(db, lambda uid, ex: adapter_for(db, uid, ex)))

    @asynccontextmanager
    async def lifespan(_app):
        info = tradfi_info()                # причина, по которой режим TradFi выключен, видна в журнале сервера (docker compose logs backend)
        if not info["available"]:
            logging.getLogger("tradfi").warning("режим TradFi выключен: %s (TRADFI_DB в окружении: %r)", info["reason"], os.getenv("TRADFI_DB"))
        else:
            logging.getLogger("tradfi").warning("режим TradFi включён: база %s, инструменты: %s", s.tradfi_db, ", ".join(i["id"] for i in info["instruments"]))
        wd = None
        if os.getenv("SIGNALBOT_TOKEN", "").strip() and os.getenv("WATCHDOG", "on").strip().lower() not in ("off", "0", "false"):
            wd = Watchdog(db, watchdog.telegram_notify(os.getenv("SIGNALBOT_TOKEN").strip()))        # сторож бота: пишет в Telegram, если бот молчит
            wd.start()
        candle_sync.start()                # свечи: при запуске и затем каждые CANDLES_SYNC_MIN минут
        tradfi_sync.start()                # режим TradFi: свечи, стакан и L4 из 0xArchive дописываются в marketdata.db раз в минуту
        if s.tradfi_signals:
            if not tradfi_notifier.start():            # сигналы TradFi в Telegram: поток читает ту же базу и пишет в чаты пользователей
                logging.getLogger("tradfi").warning("сигналы TradFi в Telegram выключены: %s", tradfi_notifier.off)
        else:
            tradfi_notifier.off = "выключено (TRADFI_SIGNALS=false)"
        sync.start()                       # подгрузка при запуске сервера и затем каждые HISTORY_SYNC_MIN минут (по умолчанию каждую минуту) или по расписанию HISTORY_SYNC_AT
        yield
        if wd:
            wd.stop()
        sync.stop()
        candle_sync.stop()
        tradfi_sync.stop()
        tradfi_notifier.stop()

    limiter = LoginLimiter()
    app = FastAPI(title="telebot-maverick backtest viewer", lifespan=lifespan, dependencies=[Depends(make_dependency(db, s))])
    app.add_middleware(TimingMiddleware)             # сколько занимает каждый запрос: медленные — в журнал, счётчики — GET /api/timings
    app.add_middleware(CORSMiddleware, allow_origins=s.cors_origins, allow_methods=["*"], allow_headers=["*"])
    app.state.settings, app.state.store, app.state.jobs, app.state.sync = s, store, jobs, sync

    @app.get("/api/timings")
    def api_timings(request: Request, reset: bool = Query(False, description="обнулить счётчики после чтения")):
        """Где тратится время сервера: по каждому запросу и тяжёлому проходу — сколько раз, суммарно, в среднем и максимум; последние медленные (дольше SLOW_LOG_SEC). Только администратору."""
        if s.auth_enabled and not request.state.user["is_admin"]:
            raise HTTPException(403, "Только администратору")
        out = timings.snapshot()
        if reset:
            timings.reset()
        return out

    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.get("/api/config")
    def config():
        tfs = {}
        for sym in store.symbols():
            try:
                tfs[sym] = store.timeframes(sym)
            except FileNotFoundError:
                tfs[sym] = []
        return {"defaults": s.defaults, "timeframes": tfs, "exchange": s.exchange, "symbols": store.symbols(),
                "user_symbols": store.user_symbols(), "symbol": s.symbol, "tf": s.candle_tf, "max_bars": s.max_bars,
                "data": store.info(), "tradfi": tradfi_info(), "platform": store.platform.info()}

    def tradfi_info():
        """Режим «TradFi»: включён, только если база marketdata.db (TRADFI_DB) открывается и в ней есть инструменты со свечами и стаканом; иначе — причина (reason)."""
        t = store.tradfi
        why = t.problem()
        if why:
            return {"available": False, "instruments": [], "reason": f"База TradFi не подключена: {why}. Путь задаёт TRADFI_DB; в Docker это путь внутри контейнера (том data = /app/data), см. DEPLOY.md"}
        ready = [i for i in t.instruments() if i["ready"]]
        if not ready:
            return {"available": False, "instruments": [], "reason": f"В базе {t.path} нет ни одного инструмента со свечами и стаканом (нужны минутные свечи и стакан 30m / 30m_avg / l4_30m_avg)"}
        return {"available": True, "reason": None, "instruments": [
            {**i, "symbol": symbol_of(i["id"]), "label": i["id"].upper(), "default_source": t.default_source(i["id"]),
             "timeframes": [x for x in UI_TIMEFRAMES]} for i in ready]}

    @app.get("/api/tradfi/instruments")
    def tradfi_instruments():
        return tradfi_info()

    @app.get("/api/tradfi/status")
    def tradfi_status(instrument: str = Query(..., description="например gold")):
        """Версия данных инструмента и до какого момента дошли свечи и стакан: по версии страница понимает, что пора пересчитать."""
        t = store.tradfi
        why = t.problem()
        if why:
            raise HTTPException(404, f"База TradFi не подключена: {why}")
        try:
            t.info(instrument)
        except KeyError as e:
            raise HTTPException(422, str(e.args[0]))
        return {"instrument": instrument, "version": t.version(instrument), **t.status(instrument), "sync": tradfi_sync.snapshot(instrument)}

    @app.get("/api/tradfi/presets")
    def tradfi_preset_list(request: Request, instrument: str = Query(..., description="например gold")):
        """Наборы этого инструмента из папки TRADFI_PRESETS (presets/<инструмент>/*.json), свежие первыми: из tradfi_smart (видны всем) и сохранённые с сайта (видны владельцу)."""
        folder = s.tradfi_presets / instrument
        return {"dir": str(s.tradfi_presets), "exists": folder.is_dir(), "presets": tradfi_presets.list_presets(s.tradfi_presets, instrument, request.state.user["id"])}

    @app.get("/api/tradfi/presets/{instrument}/{file}")
    def tradfi_preset_get(instrument: str, file: str, request: Request):
        data = tradfi_presets.read_preset(s.tradfi_presets, instrument, file, request.state.user["id"])
        if data is None:
            raise HTTPException(404, "Такого набора нет")
        return data

    class PresetSaveIn(BaseModel):
        name: str = Field(min_length=1, max_length=120, description="имя набора (станет именем файла)")
        preset: dict = Field(description="набор в формате tradfi_smart: {settings: {...}, results?: {...}}")
        overwrite: bool = Field(False, description="заменить свой набор с таким именем")

    @app.post("/api/tradfi/presets/{instrument}")
    def tradfi_preset_save(instrument: str, body: PresetSaveIn, request: Request):
        """Сохраняет набор с сайта в библиотеку на сервере: presets/<инструмент>/<имя>.json, формат tradfi_smart. Потом он виден в списке «Наборы» и применяется как любой другой."""
        if instrument not in {i["id"] for i in store.tradfi.instruments()}:
            raise HTTPException(422, f"Неизвестный инструмент «{instrument}»")
        uid = request.state.user["id"]
        try:
            file = tradfi_presets.save_preset(s.tradfi_presets, instrument, body.name, body.preset, uid, body.overwrite)
        except tradfi_presets.PresetError as e:
            raise HTTPException(e.status, str(e)) from None
        return {"file": file, "dir": str(s.tradfi_presets), "presets": tradfi_presets.list_presets(s.tradfi_presets, instrument, uid)}

    @app.delete("/api/tradfi/presets/{instrument}/{file}")
    def tradfi_preset_delete(instrument: str, file: str, request: Request):
        """Удаляет свой набор, сохранённый с сайта (наборы из tradfi_smart и чужие не удаляются)."""
        uid = request.state.user["id"]
        try:
            tradfi_presets.delete_preset(s.tradfi_presets, instrument, file, uid)
        except tradfi_presets.PresetError as e:
            raise HTTPException(e.status, str(e)) from None
        return {"presets": tradfi_presets.list_presets(s.tradfi_presets, instrument, uid)}

    @app.post("/api/tradfi/sync/run")
    def tradfi_sync_run():
        """Обновить базу TradFi прямо сейчас, не дожидаясь очередной минуты."""
        if not tradfi_sync.enabled:
            raise HTTPException(409, tradfi_sync.disabled_reason or "Обновление базы TradFi выключено")
        return {"started": tradfi_sync.trigger(), **tradfi_sync.snapshot()}

    # ---------------- сигналы TradFi в Telegram ----------------
    class SignalSubIn(BaseModel):
        name: str = Field(min_length=1, max_length=60, description="имя конфига в сообщениях")
        params: dict = Field(description="настройки бэктеста режима TradFi (то же тело, что у /api/backtest)")

    class SignalPauseIn(BaseModel):
        paused: bool

    class SignalAutoIn(BaseModel):
        exchange: str = Field(description="биржа: hyperliquid (и hyperliquid2…), bybit, upscale, blofin")
        open: Optional[bool] = Field(None, description="открывать позиции по сигналам этого конфига на бирже")
        base: Optional[str] = Field(None, description="от чего считать размер: config (депозит конфига) или account (капитал счёта)")
        trade_pct: Optional[float] = Field(None, description="своя доля капитала на сделку для этой биржи, % (пусто — как в конфиге)")
        leverage: Optional[float] = Field(None, description="своё плечо для этой биржи (пусто — как в конфиге)")
        stack: Optional[int] = Field(None, description="сколько позиций конфига держать по одному тикеру на этой бирже: 1 — одна (по умолчанию), больше — каждый новый сигнал открывает свою позицию "
                                                       "со своим объёмом, стопом и тейками (предел задаёт TRADFI_AUTO_MAX_STACK)")
        foreign: Optional[bool] = Field(None, description="игнорировать чужие позиции: входить и рядом с позицией по тикеру, которую бот не вёл (ручная сделка, другой конфиг), в ту же сторону; "
                                                          "встречную позицию бот по-прежнему не трогает")

    def signal_call(action, *args):
        try:
            return action(*args)
        except SignalRefused as e:
            raise HTTPException(e.status, str(e)) from None
        except TelegramError as e:
            raise HTTPException(502, str(e)) from None

    @app.get("/api/tradfi/signals")
    def tradfi_signals(request: Request):
        """Какие конфиги TradFi отслеживаются, что с отправкой в Telegram и итоги по каждому."""
        return tradfi_notifier.status(request.state.user)

    @app.post("/api/tradfi/signals")
    def tradfi_signals_add(body: SignalSubIn, request: Request):
        """Включает сигналы по настройкам бэктеста: присылаются только входы после включения. Сразу приходит сообщение о том, что именно включено."""
        sub_id = signal_call(tradfi_notifier.subscribe, request.state.user, body.name, body.params)
        return {"id": sub_id, **tradfi_notifier.status(request.state.user)}

    @app.put("/api/tradfi/signals/{sub_id}")
    def tradfi_signals_pause(sub_id: int, body: SignalPauseIn, request: Request):
        """Пауза: новые входы не присылаются, а итоги по открытым позициям продолжают приходить."""
        if not db.pause_tradfi_sub(request.state.user["id"], sub_id, body.paused):
            raise HTTPException(404, "Такого конфига в списке нет")
        return tradfi_notifier.status(request.state.user)

    @app.delete("/api/tradfi/signals/{sub_id}")
    def tradfi_signals_remove(sub_id: int, request: Request, force: bool = Query(False, description="убрать, даже если по конфигу открыты позиции на биржах")):
        """Выключает сигналы по конфигу. Если по нему открыты позиции на биржах, нужен force=true: без конфига бот перестаёт их вести (безубыток, закрытие по развороту и перед выходными)."""
        user = request.state.user
        if not force:
            why = signal_call(tradfi_notifier.removal_blocker, user, sub_id)
            if why:
                raise HTTPException(409, why)
        else:
            signal_call(tradfi_notifier.drop_orders, user, sub_id)           # ждущие лимитные входы снимаются: без конфига их исполнение осталось бы без стопа и тейков
        if not db.remove_tradfi_sub(user["id"], sub_id):
            raise HTTPException(404, "Такого конфига в списке нет")
        return tradfi_notifier.status(user)

    @app.get("/api/tradfi/signals/{sub_id}/config")
    def tradfi_signals_config(sub_id: int, request: Request):
        """Настройки отслеживаемого конфига в виде конфига Maverick (то же тело, что у /api/backtest): их можно применить на странице бэктеста — кнопкой «В бэктест» у конфига."""
        sub = db.tradfi_sub(request.state.user["id"], sub_id)
        if sub is None:
            raise HTTPException(404, "Такого конфига в списке нет")
        return {"name": sub["name"], "instrument": sub["instrument"], "params": sub["params"]}

    @app.put("/api/tradfi/signals/{sub_id}/auto")
    def tradfi_signals_auto(sub_id: int, body: SignalAutoIn, request: Request):
        """Автоторговля конфига на одной бирже: включить / выключить «открывать по сигналам», база размера, своя доля и плечо, число позиций по тикеру. Без подключённого счёта действия только пишутся в журнал (симуляция)."""
        patch = {k: v for k, v in body.model_dump().items() if k != "exchange" and k in body.model_fields_set}
        signal_call(tradfi_notifier.set_auto, request.state.user, sub_id, body.exchange, patch)
        return tradfi_notifier.status(request.state.user)

    @app.get("/api/tradfi/tickers")
    def tradfi_tickers(request: Request, check: bool = Query(False, description="спросить у подключённых счетов, есть ли такие контракты")):
        """Тикеры инструментов TradFi на биржах (по таблице и TRADFI_TICKERS); check=true — проверка по живым спискам рынков подключённых счетов."""
        return tradfi_notifier.tickers_report(request.state.user, check)

    @app.post("/api/tradfi/signals/test")
    def tradfi_signals_test(request: Request):
        """Проверка связи: присылает в Telegram короткое сообщение."""
        signal_call(tradfi_notifier.test, request.state.user)
        return tradfi_notifier.status(request.state.user)

    @app.post("/api/tradfi/signals/{sub_id}/example")
    def tradfi_signals_example(sub_id: int, request: Request):
        """Присылает последний вход конфига и его итог, чтобы увидеть, как выглядят сообщения."""
        sent = signal_call(tradfi_notifier.example, request.state.user, sub_id)
        return {"sent": sent, **tradfi_notifier.status(request.state.user)}

    # ---------------- вход, выход, профиль ----------------
    def public_user(u):
        return {"login": u["login"], "is_admin": u["is_admin"], "telegram": bool(u["telegram_id"]), "telegram_name": u["telegram_name"]}

    @app.get("/api/auth/status")
    def auth_status():
        return {"auth_enabled": s.auth_enabled, "users_exist": db.user_count() > 0}

    @app.get("/api/auth/me")
    def auth_me(request: Request):
        if not s.auth_enabled:
            return {"auth_enabled": False, "user": public_user(request.state.user), "bot_username": s.bot_username}
        user = db.session_user(request.cookies.get(COOKIE))
        if not user:
            raise HTTPException(401, "Требуется вход")
        return {"auth_enabled": True, "user": public_user(user), "bot_username": s.bot_username}

    @app.post("/api/auth/login")
    def auth_login(body: LoginIn, request: Request, response: Response):
        key = ((request.client.host if request.client else "?"), body.login.lower())
        limiter.check(key)
        user = db.check_login(body.login, body.password)
        if not user:
            limiter.fail(key)
            raise HTTPException(401, "Неверный логин или пароль")
        limiter.ok(key)
        token = db.create_session(user["id"], s.session_days)
        response.set_cookie(COOKIE, token, max_age=int(s.session_days * 86400), httponly=True, samesite="lax", secure=s.cookie_secure, path="/")
        return {"user": public_user(user), "bot_username": s.bot_username}

    @app.post("/api/auth/logout")
    def auth_logout(request: Request, response: Response):
        db.delete_session(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    @app.post("/api/me/telegram/link-code")
    def telegram_link_code(request: Request):
        """Одноразовый код (10 минут): отправьте его боту командой /link КОД — Telegram привяжется к этому пользователю."""
        return {"code": db.create_link_code(request.state.user["id"]), "ttl_min": 10, "bot_username": s.bot_username}

    @app.delete("/api/me/telegram")
    def telegram_unlink(request: Request):
        db.unlink_telegram(request.state.user["id"])
        return {"ok": True}

    # ---------------- текущие метрики и подгрузка истории ----------------
    @app.get("/api/latest")
    def latest():
        """Последний отчёт каждого источника: DG / DL / DS, топ-коин, ликвидации."""
        out = []
        for src in s.sources.values():
            try:
                row = store.latest(src.id)
            except FileNotFoundError:
                row = None
            out.append({"id": src.id, "label": src.label, "report": row})
        return {"sources": out}

    @app.get("/api/sync")
    def sync_status():
        return {**sync.snapshot(), "candles": candle_sync.snapshot()}

    @app.post("/api/sync/run")
    def sync_run():
        """Подгрузить новые сообщения прямо сейчас (не дожидаясь очередного срока)."""
        if not sync.enabled:
            raise HTTPException(409, sync.disabled_reason or "Подгрузка выключена")
        return {"started": sync.trigger(), **sync.snapshot()}

    # ---------------- свечи ----------------
    @app.get("/api/candles")
    def candles(start: "int | None" = Query(None, description="мс, UTC"), end: "int | None" = Query(None, description="мс, UTC"),
                max_bars: "int | None" = Query(None, ge=100, le=20000),
                tf: "int | None" = Query(None, ge=1, description="таймфрейм, сек; без него подбирается автоматически"),
                symbol: "str | None" = Query(None, description="актив; по умолчанию SYMBOL_DEFAULT")):
        try:
            tf_, bars, truncated = store.window(start, end, max_bars or s.max_bars, tf, symbol)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except KeyError as e:
            raise HTTPException(422, str(e.args[0]))
        return {"tf": tf_, "bars": bars, "truncated": truncated}

    @app.post("/api/candles/refresh")
    def refresh(request: Request, symbol: "str | None" = Query(None)):
        """Ставит в фон загрузку/докачку свечей актива и сразу возвращает задачу (ход — GET /api/jobs)."""
        try:
            sym = store._symbol(symbol)
        except KeyError as e:
            raise HTTPException(422, str(e.args[0]))
        job, created = jobs.submit(sym)
        return {"job": job.to_dict(request.state.user["id"]), "created": created}

    # ---------------- активы ----------------
    @app.post("/api/assets")
    def add_asset(body: AssetIn, request: Request):
        """Добавляет актив: проверяет символ на бирже и запускает в фоне загрузку свечей.
        Если актив уже есть, а свечей нет — тоже запускает загрузку."""
        try:
            sym = normalize_symbol(body.symbol)
        except ValueError as e:
            raise HTTPException(422, str(e))
        added = False
        if sym not in store.symbols():
            try:
                available = markets.symbols()
            except MarketsError as e:
                raise HTTPException(503, f"{e}. Проверить символ сейчас не получилось, попробуйте позже.")
            if sym not in available:
                near = markets.suggest(sym)
                raise HTTPException(422, f"Актива {sym} нет на {s.exchange}." + (f" Похожие: {', '.join(near)}" if near else ""))
            added = store.add_symbol(sym)
        job = None
        if added or not store.has_candles(sym):
            job, _ = jobs.submit(sym)
        return {"symbol": sym, "added": added, "job": job.to_dict(request.state.user["id"]) if job else None}

    @app.delete("/api/assets")
    def remove_asset(symbol: str = Query(...)):
        """Убирает из списка актив, добавленный из интерфейса (файл со свечами остаётся на диске)."""
        if symbol == s.symbol:
            raise HTTPException(422, "Актив по умолчанию убрать нельзя")
        if jobs.active(symbol, kind="candles"):
            raise HTTPException(409, "По активу идёт загрузка свечей — дождитесь её завершения")
        if not store.remove_symbol(symbol):
            raise HTTPException(404, "Такого добавленного актива нет (активы из SYMBOLS в .env убираются только в .env)")
        return {"ok": True}

    # ---------------- фоновые задачи ----------------
    @app.get("/api/jobs")
    def list_jobs(request: Request):
        uid = request.state.user["id"]
        return {"jobs": [j.to_dict(uid) for j in jobs.list()]}

    @app.post("/api/jobs/{job_id}/ack")
    def ack_job(job_id: int, request: Request):
        uid = request.state.user["id"]
        j = jobs.ack(job_id, uid)
        if j is None:
            raise HTTPException(404, "Задача не найдена")
        return j.to_dict(uid)

    # ---------------- бэктест ----------------
    @app.post("/api/backtest")
    def run(params: BacktestParams):
        try:
            return run_backtest(store, s.defaults, params, available_fn=available_fn)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ParamError as e:
            raise HTTPException(422, str(e))

    @app.post("/api/montecarlo")
    def montecarlo_run(req: MonteCarloRequest):
        """Монте-Карло по сделкам стратегии: разброс итога и просадки при другом порядке/составе сделок."""
        try:
            return run_montecarlo(store, s.defaults, req, available_fn=available_fn)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ParamError as e:
            raise HTTPException(422, str(e))

    @app.post("/api/walkforward")
    def walkforward_run(req: WalkForwardRequest):
        """Walk-forward: подбор параметров на окне и проверка на следующем, окна сдвигаются. Показывает, не подогнана ли стратегия под прошлое."""
        try:
            return run_walkforward(store, s.defaults, req, available_fn=available_fn)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ParamError as e:
            raise HTTPException(422, str(e))

    @app.post("/api/top/download")
    def top_download(params: BacktestParams, request: Request):
        """Ставит в фон загрузку недостающих окон свечей топ-коинов (момент сигнала + TOP_DAYS) для текущих параметров."""
        try:
            res = run_backtest(store, s.defaults, params, available_fn=available_fn)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ParamError as e:
            raise HTTPException(422, str(e))
        items = (res["top"].get("pending") or {}).get("items") or []
        if not items:
            return {"job": None, "created": False, "windows": 0}
        windows = {}
        for it in items:
            windows.setdefault(it["symbol"], []).append([it["from"], it["to"]])
        job, created = jobs.submit("top", kind="top", label=f"Топ-коины: {len(windows)} монет", payload={"windows": windows}, total=len(windows))
        return {"job": job.to_dict(request.state.user["id"]), "created": created, "windows": len(items)}

    # ---- состояние интерфейса (выбранные источник/актив/ТФ и параметры по каждой связке) хранится на сервере ----
    @app.get("/api/ui-state")
    def get_ui_state(request: Request):
        return db.get_ui_state(request.state.user["id"])

    @app.put("/api/ui-state")
    def put_ui_state(request: Request, state: dict = Body(...)):
        if len(json.dumps(state)) > 500_000:
            raise HTTPException(413, "Слишком большое состояние")
        db.put_ui_state(request.state.user["id"], state)
        return {"ok": True}

    # ---- мониторинг открытых позиций и автомод ----

    @app.post("/api/monitor")
    def monitor(request: Request, body: dict = Body(default={})):
        """Открытые позиции по конфигам бота пользователя (и, если runs=true, по его сохранённым прогонам) со всеми уровнями и цифрами.
        Это расчёт стратегии по свечам, а не позиции на бирже."""
        uid = request.state.user["id"]
        entries = [{**evaluate_entry(store, s.defaults, f"#{c['id']} {c['name']}", c["id"], c["params"], c["auto"], c["paused"], available_fn),
                    "title": c["name"], "baseline": c["baseline"], "alerts": c["alerts"], "tf": c["tf"], "catchup": c["catchup"], "pending_entry": db.get_pending(c["id"]),
                    "ex": c["ex"], "pending_entries": {r["exchange"]: r for r in db.pending_of(c["id"])}} for c in db.list_configs(uid)]
        if body.get("runs"):                                      # сохранённые прогоны пользователя — тоже в мониторинг (без автомода)
            entries += [evaluate_entry(store, s.defaults, f"Прогон: {r['name']}", None, r["params"], None, False, available_fn) for r in db.list_runs(uid)
                        if r["params"].get("entry_mode") not in ("tradfi", "platform") and not r["params"].get("be_after_move_pct") and not backtest_only_entry(r["params"])]       # режим TradFi, перенос стопа по движению цены и вход по пересечению — только в бэктесте
        ads = _adapters(request, db)
        subs = db.tradfi_subs(uid)                                    # конфиги TradFi (раздел «Сигналы в Telegram»): расчёт по их настройкам и статусы позиций на биржах
        with timings.measure("monitor.accounts"):                      # капитал на биржах: все биржи опрашиваются одновременно
            accounts = dict(zip(ads, _gather(lambda a: manage_mod.account_quick(a, uid), ads.values())))
        return {"entries": entries, "tradfi": [tradfi_views.entry(store, s.defaults, sub, tradfi_notifier.trades_of(sub)) for sub in subs],
                "log": db.list_auto_log(uid, 50), "exchange": ads["hyperliquid"].describe(), "bot": watchdog.bot_status(db),
                "account": accounts["hyperliquid"],
                "exchanges": {n: a.describe() for n, a in ads.items()}, "accounts": accounts,
                "data": {"source": "Binance (свечи)", "now": int(time.time() * 1000)}}

    @app.get("/api/monitor/tradfi/{sub_id}")
    def monitor_tradfi_detail(sub_id: int, request: Request):
        """Подробности конфига TradFi: позиция по расчёту, история сделок, статистика и его записи в журнале автомода."""
        uid = request.state.user["id"]
        sub = db.tradfi_sub(uid, sub_id)
        if sub is None:
            raise HTTPException(404, "Такого конфига TradFi нет")
        out = tradfi_views.entry(store, s.defaults, sub, tradfi_notifier.trades_of(sub), detail=True)
        tag = f"TradFi · {sub['name']}"
        out["log"] = [x for x in db.list_auto_log(uid, 500) if (x["details"] or {}).get("config") == tag][:30]
        return out

    def _guard(fn, *a, **k):
        try:
            return fn(*a, **k)
        except ManageError as e:
            raise HTTPException(e.code, str(e))

    def _own(request, config_id):
        return _guard(own_config, db, request.state.user["id"], config_id)

    @app.post("/api/monitor/configs/import")
    def monitor_import(request: Request, body: dict = Body(...)):
        """Добавить конфиги бота прямо с сайта (то же, что отправить их боту в Telegram). text — JSON: один конфиг, «голый» объект параметров, список или пакет {"configs": [...]}
        (до 30 штук); name — имя (только если конфиг один; иначе берётся из JSON или строится из источника и актива); replace=true — конфиг с таким же именем заменяется (его автомод и состояние расчёта
        начинаются заново), иначе новый получает свободное имя. -> {added: [{id, name, created, ignored}], errors: [{name, error}]}; 422, если не принят ни один."""
        text, name, replace = body.get("text"), body.get("name"), body.get("replace", False)
        if not isinstance(text, str) or not text.strip():
            raise HTTPException(422, "Пришлите JSON конфига в поле text")
        if len(text) > 2_000_000:
            raise HTTPException(413, "Слишком большой файл конфигов (максимум 2 МБ)")
        if name is not None and not isinstance(name, str) or not isinstance(replace, bool):
            raise HTTPException(422, "name — строка, replace — true или false")
        try:
            added, errors = botconfigs.import_configs(db, request.state.user["id"], text, s.defaults, s.sources, (name or "").strip()[:60] or None, replace=replace)
        except botconfigs.ConfigError as e:
            raise HTTPException(422, str(e))
        if not added:
            raise HTTPException(422, "Не принято: " + "; ".join(f"{x['name']}: {x['error']}" for x in errors))
        db.add_auto_log(request.state.user["id"], added[0]["id"], "config_import", None, None, "info", {"configs": [x["id"] for x in added], "errors": len(errors), "replace": replace, "source": "web"})
        return {"added": added, "errors": errors}

    @app.get("/api/monitor/configs/{config_id}")
    def monitor_detail(config_id: int, request: Request):
        """Подробности по одной стратегии: позиция по ногам, статистика, история закрытых сделок, параметры и её журнал действий."""
        c = _own(request, config_id)
        e = evaluate_entry(store, s.defaults, f"#{c['id']} {c['name']}", c["id"], c["params"], c["auto"], c["paused"], available_fn, detail=True)
        return {**e, "title": c["name"], "baseline": c["baseline"], "alerts": c["alerts"], "tf": c["tf"], "created": c["created"], "ex": c["ex"],
                "log": db.list_auto_log(request.state.user["id"], 30, config_id)}

    @app.post("/api/monitor/configs/{config_id}/pause")
    def monitor_pause(config_id: int, request: Request, body: dict = Body(...)):
        """Пауза / возобновление конфига бота: на паузе бот не считает и не шлёт сигналы, автомод выключен; при возобновлении сигналы, пропущенные на паузе, не накапливаются."""
        return {"paused": _guard(set_paused, db, request.state.user["id"], config_id, bool(body.get("paused")))}

    @app.put("/api/monitor/configs/{config_id}/name")
    def monitor_rename(config_id: int, request: Request, body: dict = Body(...)):
        c = _own(request, config_id)
        name = str(body.get("name") or "").strip()[:60]
        if not name:
            raise HTTPException(422, "Пустое имя")
        try:
            db.update_config(c["id"], name=name)
        except DbError as e:
            raise HTTPException(409, str(e))
        return {"name": name}

    @app.delete("/api/monitor/configs/{config_id}")
    def monitor_delete(config_id: int, request: Request):
        _guard(remove_config, db, request.state.user["id"], config_id, _adapters(request, db))
        return {"ok": True}

    @app.get("/api/monitor/configs/{config_id}/export")
    def monitor_export(config_id: int, request: Request):
        c = _own(request, config_id)
        return {"format": "maverick-config", "version": 1, "name": c["name"], "tf": c["tf"], "params": c["params"]}

    @app.put("/api/monitor/configs/{config_id}/auto")
    def set_auto_ep(config_id: int, request: Request, body: dict = Body(...)):
        """Автомод конфига: open — открывать позиции и доборы по сигналу, manage — переставлять стоп (БУ), закрывать и т.д. Выключен, пока явно не включён.
        base — от чего считать размер входа: config (депозит из конфига, по умолчанию) или account (реальный капитал на бирже).
        exchange — на какой бирже (hyperliquid по умолчанию, bybit): у каждой биржи свои переключатели и свой счёт."""
        exchange = _guard(manage_mod.exchange_name, body.get("exchange")) if body.get("exchange") is not None else "hyperliquid"
        ad = _adapter(request, db, exchange)
        new = _guard(set_auto, db, ad, request.state.user["id"], config_id, body.get("open"), body.get("manage"), body.get("base"), exchange)
        return {"auto": new, "exchange": ad.describe(), "target": exchange}

    @app.put("/api/monitor/configs/{config_id}/exchange/{exchange}")
    def exchange_cfg_ep(config_id: int, exchange: str, request: Request, body: dict = Body(...)):
        """Настройки конфига ТОЛЬКО для этой биржи (поверх параметров конфига): trade_pct, leverage, pyramid_pct, pyramid_leverage, entry_limit_pct, entry_limit_dir, entry_limit_ttl_h.
        null у ключа — убрать настройку (брать из конфига). Действуют на новые входы на этой бирже; сигналы и правила выхода (стоп, тейки, БУ) общие, из конфига."""
        exchange = _guard(manage_mod.exchange_name, exchange)
        patch = {k: body[k] for k in manage_mod.EXCHANGE_OVERRIDES if k in body}
        return {"over": _guard(manage_mod.set_ex_over, db, _adapter(request, db, exchange), request.state.user["id"], config_id, exchange, **patch), "exchange": exchange}

    @app.put("/api/monitor/configs/{config_id}/sizing")
    def sizing_ep(config_id: int, request: Request, body: dict = Body(...)):
        """Размер входа конфига: trade_pct — % депозита (маржа) на вход, leverage — плечо; при пирамидинге ещё pyramid_pct и pyramid_leverage. Действует на новые входы и на все расчёты."""
        new = {k: body[k] for k in ("trade_pct", "leverage", "pyramid_pct", "pyramid_leverage") if k in body}
        return {"sizing": _guard(set_sizing, db, _adapter(request, db), request.state.user["id"], config_id, **new)}

    @app.put("/api/monitor/configs/{config_id}/catchup")
    def catchup_ep(config_id: int, request: Request, body: dict = Body(...)):
        """«Догнать свежий сигнал»: on — включить, age_min — не старше стольких минут, move_pct — цена не ушла в прибыль больше чем на столько % от цены сигнала."""
        new = _guard(set_catchup, db, _adapter(request, db), request.state.user["id"], config_id, body.get("on"), body.get("age_min"), body.get("move_pct"))
        return {"catchup": new}

    @app.post("/api/monitor/auto/off")
    def auto_off(request: Request):
        return {"disabled": auto_off_all(db, request.state.user["id"])}

    def _pf_date(v):
        """Дата периода портфеля «ГГГГ-ММ-ДД» или None (мусор — тоже None)."""
        if not isinstance(v, str):
            return None
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            return None
        return v

    def _pf_prefs(uid):
        p = db.get_pref(uid, "portfolio", {}) or {}
        ex = [int(x) for x in p.get("exclude", []) if isinstance(x, int)]
        td = p.get("total_deposit")
        sz = {}
        for k, v in (p.get("sizing") or {}).items():
            if isinstance(v, dict) and str(k).isdigit():
                e = {n: float(v[n]) for n in ("trade_pct", "leverage") if isinstance(v.get(n), (int, float)) and not isinstance(v.get(n), bool)}
                if e:
                    sz[str(int(k))] = e
        g = portfolio_guards.normalize(p)
        return {"exclude": ex, "total_deposit": float(td) if isinstance(td, (int, float)) and td > 0 else None, "sizing": sz,
                "compound": p.get("compound") if isinstance(p.get("compound"), bool) else None, "margin_cap_pct": g["margin_cap_pct"], "side_pause": g["side_pause"],
                "date_from": _pf_date(p.get("date_from")), "date_to": _pf_date(p.get("date_to"))}

    @app.get("/api/portfolio/prefs")
    def portfolio_prefs(request: Request):
        return _pf_prefs(request.state.user["id"])

    @app.put("/api/portfolio/prefs")
    def portfolio_prefs_put(request: Request, body: dict = Body(...)):
        """Период расчёта (date_from / date_to — «ГГГГ-ММ-ДД», null — без границы), какие стратегии учитывать в портфеле, общий депозит (null — у каждой свой), сложный процент, размеры «что если» и защита портфеля: лимит занятой маржи (margin_cap_pct, % баланса)
        и пауза стороны после серии убытков (side_pause: losses, window_h, pause_h); null — выключено. Хранится у пользователя на сервере, те же правила применяет автоторговля."""
        uid = request.state.user["id"]
        cur = _pf_prefs(uid)
        if "exclude" in body:
            if not isinstance(body["exclude"], list) or not all(isinstance(x, int) for x in body["exclude"]):
                raise HTTPException(422, "exclude — список номеров стратегий")
            cur["exclude"] = sorted(set(body["exclude"]))
        if "total_deposit" in body:
            td = body["total_deposit"]
            if td is not None and (isinstance(td, bool) or not isinstance(td, (int, float)) or not 0 < td <= 1e9):
                raise HTTPException(422, "Общий депозит — число больше 0 (или null, чтобы у каждой стратегии был свой)")
            cur["total_deposit"] = float(td) if td is not None else None
        if "compound" in body:
            if body["compound"] is not None and not isinstance(body["compound"], bool):
                raise HTTPException(422, "compound: true (включить сложный процент для всех), false (выключить для всех) или null (как в конфигах)")
            cur["compound"] = body["compound"]
        for k in ("date_from", "date_to"):
            if k in body:
                if body[k] is not None and _pf_date(body[k]) is None:
                    raise HTTPException(422, "Дата периода — «ГГГГ-ММ-ДД» или null (без границы)")
                cur[k] = body[k]
        if cur.get("date_from") and cur.get("date_to") and cur["date_from"] > cur["date_to"]:
            raise HTTPException(422, "Начало периода позже конца")
        try:
            if "margin_cap_pct" in body:
                cur["margin_cap_pct"] = portfolio_guards.validate_cap(body["margin_cap_pct"])
            if "side_pause" in body:
                cur["side_pause"] = portfolio_guards.validate_side_pause(body["side_pause"])
        except ValueError as e:
            raise HTTPException(422, str(e))
        if "sizing" in body:
            raw = body["sizing"]
            if not isinstance(raw, dict):
                raise HTTPException(422, "sizing — словарь {номер стратегии: {trade_pct, leverage}}")
            new = {}
            for k, v in raw.items():
                if not str(k).isdigit() or not isinstance(v, dict):
                    raise HTTPException(422, "sizing: ключ — номер стратегии, значение — {trade_pct, leverage}")
                e = {}
                for n, lo, hi in (("trade_pct", 0.0, 100.0), ("leverage", 1.0, 125.0)):
                    if v.get(n) is None:
                        continue
                    x = v[n]
                    if isinstance(x, bool) or not isinstance(x, (int, float)) or not (lo < x <= hi if n == "trade_pct" else lo <= x <= hi):
                        raise HTTPException(422, "Доля входа — от 0 до 100 %, плечо — от 1 до 125")
                    e[n] = float(x)
                if e:
                    new[str(int(k))] = e
            cur["sizing"] = new
        db.set_pref(uid, "portfolio", cur)
        return cur

    @app.post("/api/portfolio")
    def portfolio_ep(request: Request):
        """Портфель стратегий пользователя: кривые капитала рядом, общая кривая, корреляция дневных результатов, суммарная экспозиция по активам и предупреждения о риске.
        Учитываются сохранённые настройки: отключённые стратегии не входят в расчёты, общий депозит (если задан) заменяет депозиты стратегий."""
        uid = request.state.user["id"]
        prefs = _pf_prefs(uid)
        with timings.measure("portfolio.crypto"):                   # расчёты крипто-конфигов (из кеша, если параметры и данные не менялись)
            rows = portfolio.collect(store, s.defaults, db.list_configs(uid), available_fn)
        with timings.measure("portfolio.tradfi"):                   # расчёты конфигов TradFi
            rows += [tradfi_views.portfolio_row(store, s.defaults, sub) for sub in db.tradfi_subs(uid)]

        def snapshot(item):
            name, ad = item
            try:
                with timings.measure("portfolio.exchange", exchange=name):
                    return {"equity": ad.account().get("equity") or 0.0, "positions": ad.positions()}
            except Exception:                      # биржа недоступна — её в блоке «реальная биржа» нет
                return None
        real = None
        # реальные счета всех подключённых бирж складываются (Hyperliquid в USDC, Bybit в USDT — оба ≈ доллар); опрашиваются одновременно
        for one in _gather(snapshot, [(n, a) for n, a in _adapters(request, db).items() if a.real]):
            if one is not None:
                real = one if real is None else {"equity": real["equity"] + one["equity"], "positions": real["positions"] + one["positions"]}
        with timings.measure("portfolio.build"):
            return portfolio.build_portfolio(rows, real, exclude=prefs["exclude"], total_deposit=prefs["total_deposit"], sizing=prefs["sizing"], compound=prefs["compound"],
                                             guards={"margin_cap_pct": prefs["margin_cap_pct"], "side_pause": prefs["side_pause"]}, date_from=prefs["date_from"], date_to=prefs["date_to"])

    @app.get("/api/export/{kind}.csv")
    def export_csv(kind: str, request: Request, config_id: int | None = Query(None), exchange: str = Query("hyperliquid")):
        """CSV-выгрузки: trades — сделки стратегий (расчёт; config_id — одной, иначе всех), autolog — журнал автоторговли, fills — реальные исполнения на бирже."""
        uid = request.state.user["id"]
        if kind == "trades":
            cfgs = [_own(request, config_id)] if config_id is not None else db.list_configs(uid)
            items = []
            for c in cfgs:
                try:
                    items.append((c["name"], cached_result(store, s.defaults, c["params"], available_fn)))
                except (ParamError, FileNotFoundError, KeyError, ValueError):
                    continue
            body = exporter.trades_csv(items)
        elif kind == "autolog":
            body = exporter.autolog_csv(db.list_auto_log(uid, 500, config_id))
        elif kind == "fills":
            ad = _adapter(request, db, _guard(manage_mod.exchange_name, exchange))
            if not ad.real:
                raise HTTPException(409, "Счёт биржи не подключён — реальных исполнений нет")
            try:
                body = exporter.fills_csv(ad.fills(500))
            except Exception as e:
                raise HTTPException(502, str(e))
        else:
            raise HTTPException(404, "Неизвестная выгрузка")
        return Response(body, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="maverick-{kind}.csv"'})

    @app.get("/api/digest")
    def digest_get(request: Request):
        u = request.state.user
        return {"mode": u.get("digest") or "off", "telegram": bool(u["telegram_id"]), "hour_utc": int(os.getenv("DIGEST_HOUR_UTC", "8") or 8)}

    @app.put("/api/digest")
    def digest_put(request: Request, body: dict = Body(...)):
        """Регулярная сводка в Telegram: off / daily (каждый день) / weekly (по понедельникам). Нужен привязанный Telegram."""
        mode = str(body.get("mode") or "")
        u = request.state.user
        if mode != "off" and not u["telegram_id"]:
            raise HTTPException(409, "Сводка приходит в Telegram: сначала привяжите бота (/link)")
        try:
            db.set_digest(u["id"], mode)
        except DbError as e:
            raise HTTPException(422, str(e))
        return {"mode": mode}

    @app.post("/api/panic")
    def panic_ep(request: Request, body: dict = Body(default={})):
        """Аварийная кнопка: автомод выключается у всех конфигов, все позиции на бирже закрываются по рынку, все ордера снимаются. Нужно confirm: true."""
        if body.get("confirm") is not True:
            raise HTTPException(422, "Нужно подтверждение (confirm: true)")
        return panic(db, _adapters(request, db), request.state.user["id"])

    @app.post("/api/trading/test-position")
    def test_position(request: Request, body: dict = Body(...)):
        """Тестовая позиция по BTC: маржа 1 $ (потолок 5 $), плечо подбирается так, чтобы объём прошёл минимум биржи (на Hyperliquid ордер от 10 $ объёма → плечо 10×).
        Нужно явное подтверждение; без реального адаптера — симуляция. Закрывается кнопкой «Закрыть тестовую»."""
        if body.get("confirm") is not True:
            raise HTTPException(422, "Нужно подтверждение (confirm: true)")
        return _guard(test_open, db, _adapter(request, db, body.get("exchange") or "hyperliquid"), request.state.user["id"], body.get("side", "long"), float(body.get("usd", 1.0)))

    @app.post("/api/trading/test-position/close")
    def test_position_close(request: Request, body: dict = Body(default={})):
        """Закрыть позицию по BTC на бирже целиком (reduce-only по рынку) и снять висящие ордера."""
        return _guard(test_close, db, _adapter(request, db, body.get("exchange") or "hyperliquid"), request.state.user["id"])

    @app.post("/api/trading/close-position")
    def close_position_ep(request: Request, body: dict = Body(...)):
        """Закрыть по рынку любую позицию на счёте (контракт и сторона — из списка позиций биржи), целиком или долей (share, 0…1). Нужно явное подтверждение; только реальный счёт."""
        if body.get("confirm") is not True:
            raise HTTPException(422, "Нужно подтверждение (confirm: true)")
        exchange = body.get("exchange") or "hyperliquid"
        return _guard(manage_mod.close_position, db, _adapter(request, db, exchange), request.state.user["id"], body.get("symbol"), body.get("side"), body.get("share", 1.0), exchange)

    @app.get("/api/exchange/account")
    def exchange_account(request: Request, exchange: str = "hyperliquid"):
        """Подключённый счёт пользователя на бирже (hyperliquid по умолчанию, bybit): кто подключён (адрес / ключ маскируется, секрет не отдаётся никогда), баланс, позиции, открытые ордера, последние исполнения."""
        exchange = _guard(manage_mod.exchange_name, exchange)
        return account_info(db, _adapter(request, db, exchange), request.state.user["id"], exchange)

    @app.get("/api/exchange/accounts")
    def exchange_accounts(request: Request):
        """Счета на всех биржах разом: {биржа: то же, что /api/exchange/account}."""
        uid = request.state.user["id"]
        return {"accounts": {n: account_info(db, a, uid, n) for n, a in _adapters(request, db).items()}}

    @app.delete("/api/exchange/account")
    def exchange_disconnect(request: Request, exchange: str = "hyperliquid"):
        """Отключить счёт на бирже: ключ удаляется из базы, автомод на этой бирже выключается. Подключить заново можно только через бота (/hl — Hyperliquid, /bybit — Bybit, /upscale, /blofin — BloFin, /risex — только для TradFi)."""
        exchange = _guard(manage_mod.exchange_name, exchange, True)
        return {"removed": disconnect_account(db, request.state.user["id"], exchange)}

    # ---- сохранённые прогоны: именованные снимки «параметры + ключевые цифры», у каждого пользователя свои ----
    @app.get("/api/runs")
    def list_runs(request: Request):
        return {"runs": db.list_runs(request.state.user["id"])}

    @app.post("/api/runs")
    def save_run(request: Request, body: dict = Body(...)):
        params, summary = body.get("params"), body.get("summary")
        if not isinstance(params, dict) or not isinstance(summary, dict) or len(json.dumps([params, summary])) > 100_000:
            raise HTTPException(422, "Нужны params и summary (объекты)")
        try:
            return db.save_run(request.state.user["id"], str(body.get("name") or ""), params, body.get("tf", "auto"), summary)
        except DbError as e:
            raise HTTPException(422, str(e))

    @app.delete("/api/runs/{run_id}")
    def delete_run(run_id: int, request: Request):
        if not db.delete_run(request.state.user["id"], run_id):
            raise HTTPException(404, "Прогон не найден")
        return {"ok": True}

    return app


app = create_app()
