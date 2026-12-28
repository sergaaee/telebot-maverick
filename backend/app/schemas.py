from typing import Literal, Optional, Union

from pydantic import BaseModel, Field, model_serializer


class TpLevel(BaseModel):
    pct: float = Field(gt=0, le=100, description="расстояние до тейка от цены входа, %")
    share: float = Field(gt=0, le=100, description="какая доля позиции закрывается на этом тейке, %")


Num = Union[str, int, float]          # числа в настройках TradFi приходят строками, как в наборах tradfi_smart; пустая строка — «не задано»


class TradfiCondition(BaseModel):
    depth: str = Field(max_length=8, description="глубина стакана, % от цены (например «1.5»)")
    op: Literal[">", ">=", "<", "<="]
    value: Num = Field("", description="порог отношения заявок на покупку к заявкам на продажу")
    cross: Optional[Literal["level", "up", "down"]] = Field(None, description="когда условие срабатывает: level (или не задано) — пока выполнено, как раньше; up — когда значение пересекло порог вверх (стало выше), down — вниз (стало ниже); остальные условия правила при этом выполняются. Только бэктест")

    @model_serializer(mode="wrap")
    def _without_default(self, handler):
        """Обычное условие (по уровню) в настройках выглядит как раньше — без поля cross: сохранённые наборы и ответы не меняются."""
        out = handler(self)
        if out.get("cross") in (None, "level"):
            out.pop("cross", None)
        return out


class TradfiSignal(BaseModel):
    color: Literal["up", "down"] = Field(description="up — сигнал для лонга, down — для шорта")
    on: bool = True
    conditions: list[TradfiCondition] = Field(default_factory=list, max_length=12, description="все условия должны выполняться одновременно")


class TradfiExit(BaseModel):
    takeCount: Num = "1"
    take: Num = "1"
    take2: Num = "2"
    take3: Num = "3"
    stop: Num = "1"
    breakeven: bool = False
    breakevenMove: Num = Field("", description="в безубыток после движения цены в пользу позиции на столько %, не дожидаясь тейка; пусто или 0 — выключено. Расширение Maverick, только бэктест")
    stopUnit: str = Field("pct", max_length=8, description="единица стопа: pct — % от цены входа, atr — число ATR. Расширение Maverick (в наборах tradfi_smart нет)")
    takeUnit: str = Field("pct", max_length=8, description="единица тейков: pct — %, atr — число ATR. Расширение Maverick")
    atrTf: str = Field("15m", max_length=8, description="таймфрейм свечей ATR (1m, 5m, 15m, 30m, 1h, 4h, 1d); работает, когда стоп или тейки заданы в ATR")
    atrPeriod: Num = Field("14", description="период ATR (целое число 1–200); работает, когда стоп или тейки заданы в ATR")
    shares: dict[str, list[Num]] = Field(default_factory=lambda: {"1": ["100"], "2": ["50", "50"], "3": ["40", "30", "30"]}, max_length=3)


class TradfiTrendSide(BaseModel):
    direction: Literal["above", "below"] = "above"
    periods: list[Literal[10, 20, 50, 100, 200]] = Field(default_factory=list, max_length=5)
    frames: list[Literal["1h", "4h", "1d", "1w", "1M"]] = Field(default_factory=list, max_length=5)


class TradfiTrend(BaseModel):
    long: TradfiTrendSide = Field(default_factory=lambda: TradfiTrendSide(direction="above"))
    short: TradfiTrendSide = Field(default_factory=lambda: TradfiTrendSide(direction="below"))


class TradfiExits(BaseModel):
    long: TradfiExit = Field(default_factory=TradfiExit)
    short: TradfiExit = Field(default_factory=TradfiExit)


class TradfiParams(BaseModel):
    """Настройки режима «TradFi» в виде набора tradfi_smart (ключи как в presets/*.json, поэтому наборы загружаются 1:1).
    Депозит, доля на сделку, плечо, комиссия за сторону, сложный процент, даты и выходные берутся из общих полей Maverick."""
    source: Optional[Literal["snapshot", "average", "l4"]] = Field(None, description="стакан: snapshot — снимок раз в 30 минут, average — среднее за 30 минут, l4 — среднее по L4; пусто — по умолчанию для инструмента")
    incomplete: bool = Field(False, description="учитывать данные стакана, которым нельзя полностью верить (неполные, пересечённые)")
    signals: list[TradfiSignal] = Field(default_factory=list, max_length=20, description="правила сигналов: стрелка вверх (лонг) или вниз (шорт)")
    streakUp: Num = Field("1", description="сколько отчётов подряд со стрелкой вверх нужно для входа в лонг")
    streakDown: Num = Field("1", description="сколько отчётов подряд со стрелкой вниз нужно для входа в шорт")
    streakMode: Literal["each", "once"] = Field("each", description="each — вход на каждом отчёте после нужной серии, once — только на отчёте, где серия набралась")
    maxLong: Num = Field("1", description="сколько лонгов можно держать одновременно; пусто — без ограничения")
    maxShort: Num = Field("1", description="сколько шортов можно держать одновременно; пусто — без ограничения")
    reverse: bool = Field(False, description="закрывать позицию по обратному сигналу")
    limitPct: Num = Field("0", description="вход лимитным ордером вместо рынка: на сколько % от цены сигнала (закрытия минуты сигнала) ставится ордер; 0 или пусто — по рынку")
    limitDir: Literal["pullback", "breakout"] = Field("pullback", description="pullback — на откат (лонг ниже цены сигнала, шорт выше); breakout — по ходу цены (лонг выше, шорт ниже)")
    limitTtl: Num = Field("4", description="сколько часов ордер ждёт исполнения; не исполнился — сигнал пропускается")
    exits: TradfiExits = Field(default_factory=TradfiExits, description="тейки, стоп и безубыток отдельно для лонга и шорта")
    trend: TradfiTrend = Field(default_factory=TradfiTrend, description="фильтр тренда отдельно для лонга и шорта: цена выше (ниже) выбранных EMA на выбранных таймфреймах")


class BacktestParams(BaseModel):
    """Любое поле можно не передавать — тогда берётся значение из env (backend/.env).
    Явный null отключает необязательный параметр (фильтры, --only)."""
    symbol: Optional[str] = Field(None, max_length=40)
    source: Optional[str] = Field(None, max_length=40)
    liq_source: Optional[str] = Field(None, max_length=40)
    side: Optional[Literal["both", "long", "short"]] = None
    only: Optional[Literal["local", "scalp", "global"]] = None
    local_min: Optional[float] = Field(None, ge=-10, le=10)
    scalp_min: Optional[float] = Field(None, ge=-10, le=10)
    short_local_max: Optional[float] = Field(None, ge=-10, le=10)
    short_scalp_max: Optional[float] = Field(None, ge=-10, le=10)
    global_min: Optional[float] = Field(None, ge=-10, le=10, description="порог Deep Global для лонга (null — не учитывается)")
    short_global_max: Optional[float] = Field(None, ge=-10, le=10, description="порог Deep Global для шорта (null — не учитывается)")
    confirm: Optional[int] = Field(None, ge=1, le=100)
    long_cross: Optional[Literal["level", "up", "down"]] = Field(None, description="момент входа в ЛОНГ: level — на каждом отчёте, где условие выполнено и подтверждено (как раньше); up — один раз, когда long_cross_metric пересекла свой порог вверх (значение стало не ниже порога); down — когда пересекла вниз (серия отчётов выше порога, и значение упало под него). Остальные пороги на этом отчёте выполняются. Только бэктест")
    long_cross_metric: Optional[Literal["scalp", "local", "global"]] = Field(None, description="метрика, пересечение порога которой даёт вход в лонг (при long_cross up/down); у неё должен быть порог входа")
    short_cross: Optional[Literal["level", "up", "down"]] = Field(None, description="момент входа в ШОРТ: то же, что long_cross; направление — по самому значению метрики (вверх — значение стало выше порога, вниз — ниже). Только бэктест")
    short_cross_metric: Optional[Literal["scalp", "local", "global"]] = Field(None, description="метрика, пересечение порога которой даёт вход в шорт (при short_cross up/down)")
    tps: Optional[list[TpLevel]] = Field(None, min_length=1, max_length=3, description="тейки частями (1–3), доли в сумме 100%")
    be_after_tp1: Optional[bool] = None
    be_after_move_pct: Optional[float] = Field(None, ge=0, le=100, description="стоп переносится в цену входа, когда цена ушла в пользу позиции на столько % (не дожидаясь тейка); пусто или 0 — выключено. Только бэктест")
    tp_pct: Optional[float] = Field(None, gt=0, le=100, description="устарело: один тейк на 100% (если tps не передан)")
    sl_pct: Optional[float] = Field(None, gt=0, le=100, description="стоп-лосс: % от цены входа или (sl_unit=atr) число ATR")
    sl_unit: Optional[Literal["pct", "atr"]] = Field(None, description="в чём задан стоп: pct — % от цены входа, atr — число ATR (sl_pct читается как множитель ATR)")
    tp_unit: Optional[Literal["pct", "atr"]] = Field(None, description="в чём заданы тейки: pct — % от цены входа, atr — число ATR (pct уровней в tps читается как множитель ATR)")
    atr_tf: Optional[Literal["1m", "5m", "15m", "30m", "1h", "4h", "1d"]] = Field(None, description="таймфрейм свечей, по которым считается ATR (когда стоп или тейки заданы в ATR)")
    atr_period: Optional[int] = Field(None, ge=1, le=200, description="период ATR (по Уайлдеру, как в TradingView)")
    size: Optional[float] = Field(None, gt=0, description="устарело: размер в единицах актива (в бэктесте интерфейса не используется)")
    deposit: Optional[float] = Field(None, gt=0, le=1e12, description="начальный депозит, $")
    trade_pct: Optional[float] = Field(None, gt=0, le=100, description="доля текущего депозита, которая идёт в маржу сделки, %")
    compound: Optional[bool] = Field(None, description="true — сложный процент (доля от текущего баланса), false — фиксированная сумма от начального депозита")
    leverage: Optional[float] = Field(None, ge=1, le=125, description="плечо")
    fee: Optional[float] = Field(None, ge=0, le=0.05)
    slip: Optional[float] = Field(None, ge=0, le=0.05)
    entry_limit_pct: Optional[float] = Field(None, ge=0, le=20, description="вход лимитным ордером на столько % движения цены от цены сигнала; 0 — по рынку")
    entry_limit_dir: Optional[Literal["pullback", "breakout"]] = Field(None, description="pullback — на откат (лонг ниже, шорт выше); breakout — по ходу (лонг выше, шорт ниже)")
    entry_limit_ttl_h: Optional[float] = Field(None, gt=0, le=72, description="сколько часов живёт ордер на вход")
    entry_limit_adds: Optional[bool] = Field(None, description="доборы пирамидинга тоже лимиткой (те же %, направление и срок, что у входа); работает при включённых пирамидинге и входе лимиткой")
    funding_apr: Optional[float] = Field(None, ge=-1000, le=1000, description="фандинг, % годовых (+ лонг платит, шорт получает); 0 — не учитывать")
    funding_period_h: Optional[Literal[1, 2, 4, 8, 12, 24]] = Field(None, description="период списания фандинга, часов")
    funding_mode: Optional[Literal["signed", "cost"]] = Field(None, description="signed — по знаку ставки; cost — платят обе стороны")
    cooldown_h: Optional[float] = Field(None, ge=0, le=24 * 365)
    cool_metric: Optional[Literal["scalp", "local", "global"]] = None
    cool_drop: Optional[float] = Field(None, gt=0, le=1e7)
    cool_declines: Optional[int] = Field(None, ge=1, le=50)
    liq_hours: Optional[float] = Field(None, gt=0, le=24 * 365)
    liq_frac: Optional[float] = Field(None, gt=0, le=1)
    liq_pct: Optional[float] = Field(None, ge=0, le=100)
    date_from: Optional[str] = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    date_to: Optional[str] = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    # пирамидинг, паузы между сигналами, «стоп-лосс не ставить, пока метрики выше порогов входа»
    pyramid_enabled: Optional[bool] = None
    pyramid_max: Optional[int] = Field(None, ge=1, le=20, description="максимум доборов за позицию")
    pyramid_pct: Optional[float] = Field(None, gt=0, le=100, description="размер каждого добора, % депозита")
    pyramid_avg: Optional[bool] = Field(None, description="доборы усредняют одну позицию: тейки и стоп — от новой средней цены входа")
    pyramid_gap_h: Optional[float] = Field(None, ge=0, le=24 * 365, description="минимум часов между доборами")
    pyramid_move_pct: Optional[float] = Field(None, ge=0, le=100, description="добор только если цена ушла от последнего входа не меньше чем на столько %; 0 — не проверять")
    pyramid_move_dir: Optional[Literal["any", "favor", "against"]] = Field(None, description="куда должна уйти цена: в любую сторону / в сторону позиции / против неё")
    pyramid_leverage: Optional[float] = Field(None, ge=1, le=125, description="плечо доборов; не задано (null) — как у первой ноги")
    liquidation_sim: Optional[bool] = Field(None, description="моделировать ликвидацию: касание цены ликвидации закрывает ногу с потерей всей маржи")
    maint_margin_pct: Optional[float] = Field(None, ge=0, le=20, description="поддерживающая маржа, % объёма (для цены ликвидации)")
    weekdays_only: Optional[bool] = Field(None, description="устаревшая общая галочка «только будни» = weekend_no_entry + weekend_close вместе; используется, только если эти два параметра не заданы")
    weekend_no_entry: Optional[bool] = Field(None, description="не открывать позиции (в том числе доборы и развороты) по сигналам в выходные: вход разрешён только с открытия Токио в понедельник до закрытия Нью-Йорка в пятницу")
    weekend_close: Optional[bool] = Field(None, description="закрывать позиции перед выходными: остаток закрывается по рынку к закрытию Нью-Йорка в пятницу (на friday_close_before_min минут раньше)")
    friday_close_before_min: Optional[float] = Field(None, ge=0, le=720, description="закрыть позицию в пятницу за столько минут до закрытия Нью-Йорка (и не открывать позиции за столько минут до него)")
    exit_long_ds: Optional[float] = Field(None, ge=-10, le=10, description="закрыть ЛОНГ, когда в новом отчёте DS (Scalp) не выше этого значения; пусто — не закрывать по DS. Не зависит от порога входа")
    exit_short_ds: Optional[float] = Field(None, ge=-10, le=10, description="закрыть ШОРТ, когда в новом отчёте DS (Scalp) не ниже этого значения; пусто — не закрывать по DS. Не зависит от порога входа")
    entry_mode: Optional[Literal["deep", "coin_index", "deep_coin", "dual_source", "tradfi", "platform"]] = Field(None, description="режим входа: deep — по порогам Deep Local/Scalp/Global (как обычно); coin_index — только ЛОНГ по выбранной монете в отчётах, где она есть в блоке Top Coin со значением Coin Index не ниже coin_index_min (пороги Deep не проверяются); deep_coin — обычные пороги Deep (обе стороны, как в режиме deep) И Coin Index выбранной монеты не ниже coin_index_min. dual_source — пороги Deep основного источника И пороги Deep второго источника (source2) одновременно. Только для бэктеста. tradfi — вход по перекосу стакана на инструментах TradFi (настройки в поле tradfi, символ — tradfi:<инструмент>); только для бэктеста. platform — вход по загруженным индикаторам Deep Scalp и Delta Index (platform_exchange, platform_tf; пороги scalp_min / short_scalp_max и di_min / short_di_max; only: null — оба, scalp — только Deep Scalp, local — только Delta Index); только для бэктеста")
    platform_exchange: Optional[str] = Field(None, max_length=30, description="режим platform: биржа загруженных индикаторов")
    platform_tf: Optional[str] = Field(None, max_length=4, description="режим platform: таймфрейм загруженных индикаторов (5m, 15m, 30m …)")
    di_min: Optional[float] = Field(None, ge=-1e7, le=1e7, description="режим platform, ЛОНГ: Delta Index не ниже")
    short_di_max: Optional[float] = Field(None, ge=-1e7, le=1e7, description="режим platform, ШОРТ: Delta Index не выше")
    coin_index_min: Optional[float] = Field(None, ge=-1000, le=1000, description="режимы coin_index и deep_coin: вход, когда выбранная монета есть в блоке Top Coin отчёта и её Coin Index не ниже этого значения")
    source2: Optional[str] = Field(None, max_length=40, description="режим dual_source: второй источник отчётов (id), метрики которого проверяются одновременно с основным (source)")
    src2_local_min: Optional[float] = Field(None, ge=-10, le=10, description="dual_source, ЛОНГ: Deep Local второго источника не ниже (null — не проверять)")
    src2_scalp_min: Optional[float] = Field(None, ge=-10, le=10, description="dual_source, ЛОНГ: Deep Scalp второго источника не ниже (null — не проверять)")
    src2_global_min: Optional[float] = Field(None, ge=-10, le=10, description="dual_source, ЛОНГ: Deep Global второго источника не ниже (null — не проверять)")
    src2_short_local_max: Optional[float] = Field(None, ge=-10, le=10, description="dual_source, ШОРТ: Deep Local второго источника не выше (null — не проверять)")
    src2_short_scalp_max: Optional[float] = Field(None, ge=-10, le=10, description="dual_source, ШОРТ: Deep Scalp второго источника не выше (null — не проверять)")
    src2_short_global_max: Optional[float] = Field(None, ge=-10, le=10, description="dual_source, ШОРТ: Deep Global второго источника не выше (null — не проверять)")
    src2_pair_min: Optional[float] = Field(None, ge=1, le=720, description="dual_source: отчёты двух источников считаются одним моментом, если отстоят друг от друга не больше чем на столько минут; время момента — более позднее из двух")
    tradfi: Optional[TradfiParams] = Field(None, description="режим tradfi: сигналы по стакану, серии, лимиты позиций, выходы и тренд отдельно для лонга и шорта")
    long_scalp_max: Optional[float] = Field(None, ge=-10, le=10, description="верхняя граница DS (Scalp) для входа в ЛОНГ: диапазон «scalp_min … long_scalp_max»; при DS выше лонг не открывается (экстремум); пусто — без верхней границы")
    short_scalp_min: Optional[float] = Field(None, ge=-10, le=10, description="нижняя граница DS (Scalp) для входа в ШОРТ: диапазон «short_scalp_min … short_scalp_max»; при DS ниже шорт не открывается (экстремум); пусто — без нижней границы")
    exit_long_ds_max: Optional[float] = Field(None, ge=-10, le=10, description="закрыть ЛОНГ, когда в новом отчёте DS (Scalp) не ниже этого значения («экстремум» сверху); пусто — не закрывать. Не зависит от порога входа")
    exit_short_ds_min: Optional[float] = Field(None, ge=-10, le=10, description="закрыть ШОРТ, когда в новом отчёте DS (Scalp) не выше этого значения («экстремум» снизу); пусто — не закрывать. Не зависит от порога входа")
    signal_gap_h: Optional[float] = Field(None, ge=0, le=24 * 365, description="минимум часов между открытиями позиций")
    sl_hold_strong: Optional[bool] = None
    sl_market: Optional[bool] = Field(None, description="стоп-лосс по маркету: стоп-ордера нет; цена дошла до стопа — ждём следующий отчёт, и если метрики ниже порогов входа, а цена всё ещё за стопом, закрываем по рынку")
    # торговля только по тренду (EMA на таймфрейме trend_tf)
    trend_enabled: Optional[bool] = None
    trend_emas: Optional[list[Literal[5, 10, 20, 50, 100, 200]]] = Field(None, min_length=1, max_length=6)
    trend_tf: Optional[Literal["5m", "15m", "30m", "1h", "4h", "1d"]] = None
    # топ-коины
    top_enabled: Optional[bool] = None
    top_side: Optional[Literal["both", "long", "short"]] = None
    top_tps: Optional[list[TpLevel]] = Field(None, min_length=1, max_length=3)
    top_be_after_tp1: Optional[bool] = None
    top_sl_pct: Optional[float] = Field(None, gt=0, le=100)
    top_size: Optional[float] = Field(None, gt=0, le=1e9)
    top_fee: Optional[float] = Field(None, ge=0, le=0.05)
    top_slip: Optional[float] = Field(None, ge=0, le=0.05)
    top_days: Optional[float] = Field(None, gt=0, le=30)
    top_min_value: Optional[float] = Field(None, ge=0, le=1000)


class MonteCarloRequest(BacktestParams):
    """Параметры бэктеста плюс настройки Монте-Карло."""
    runs: int = Field(1000, ge=100, le=5000, description="число прогонов")
    mode: Literal["shuffle", "bootstrap"] = Field("shuffle", description="shuffle — тот же набор сделок в случайном порядке; bootstrap — случайная выборка с возвращением")
    seed: Optional[int] = Field(None, description="зерно генератора (для воспроизводимости)")


WF_PARAMS = ("local_min", "scalp_min", "global_min", "short_local_max", "short_scalp_max", "short_global_max", "di_min", "short_di_max", "sl_pct", "confirm")


class GridAxis(BaseModel):
    param: Literal["local_min", "scalp_min", "global_min", "short_local_max", "short_scalp_max", "short_global_max", "di_min", "short_di_max", "sl_pct", "confirm"]
    values: list[float] = Field(min_length=2, max_length=30)


class WalkForwardRequest(BacktestParams):
    """Параметры бэктеста плюс настройки walk-forward: на каждом окне подбираются лучшие значения из сетки, затем проверяются на следующем отрезке."""
    grid: list[GridAxis] = Field(min_length=1, max_length=2, description="что подбирать (1–2 параметра) и какие значения перебирать")
    train_days: int = Field(90, ge=14, le=1500, description="длина окна подбора, дней")
    test_days: int = Field(30, ge=7, le=730, description="длина окна проверки, дней")
    step_days: Optional[int] = Field(None, ge=7, le=730, description="сдвиг окон; по умолчанию равен окну проверки")
    metric: Literal["pnl", "sharpe", "profit_factor", "calmar"] = Field("pnl", description="по чему выбирать лучшие значения на окне подбора")
    min_trades: int = Field(5, ge=1, le=1000, description="минимум сделок на окне подбора, чтобы значения учитывались")
