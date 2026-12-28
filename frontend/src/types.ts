export type Side = 'both' | 'long' | 'short';

/** Один тейк: расстояние до него от цены входа (%) и доля позиции (%), которая на нём закрывается. */
export interface TpLevel {
  pct: number;
  share: number;
}
export type Only = 'local' | 'scalp' | 'global' | null;
/** режим входа: deep — по порогам Deep; coin_index — только лонг по монете из блока Top Coin отчёта; deep_coin — пороги Deep И монета из блока Top Coin; dual_source — пороги Deep двух источников отчётов одновременно; tradfi — перекос стакана на инструментах TradFi; platform — загруженные индикаторы Deep Scalp и Delta Index (всё, кроме deep, — только бэктест) */
export type EntryMode = 'deep' | 'coin_index' | 'deep_coin' | 'dual_source' | 'tradfi' | 'platform';

// ---------- режим «TradFi»: настройки в виде наборов tradfi_smart (числа — строками, как в файлах наборов) ----------
export type TradfiBookSource = 'snapshot' | 'average' | 'l4';
export type TradfiOp = '>' | '>=' | '<' | '<=';
/** когда условие срабатывает: по уровню (пока выполнено) или при пересечении порога вверх / вниз (только бэктест); поле не задано — по уровню */
export type TradfiCross = 'up' | 'down';
export interface TradfiCondition { depth: string; op: TradfiOp; value: string; cross?: TradfiCross }
export interface TradfiSignal { color: 'up' | 'down'; on: boolean; conditions: TradfiCondition[] }
export interface TradfiExit {
  takeCount: string;
  take: string;
  take2: string;
  take3: string;
  stop: string;
  breakeven: boolean;
  /** в безубыток после движения цены в пользу на столько %; пусто — выключено (только бэктест) */
  breakevenMove: string;
  /** единицы стопа и тейков: % от цены входа или число ATR (в ATR поля stop и take* — множители) */
  stopUnit: 'pct' | 'atr';
  takeUnit: 'pct' | 'atr';
  /** таймфрейм и период ATR (работают, когда хотя бы одна единица — ATR) */
  atrTf: string;
  atrPeriod: string;
  shares: Record<'1' | '2' | '3', string[]>;
}
export interface TradfiTrendSide { direction: 'above' | 'below'; periods: number[]; frames: string[] }
export interface TradfiParams {
  /** стакан для сигналов; null — по умолчанию для инструмента */
  source: TradfiBookSource | null;
  incomplete: boolean;
  signals: TradfiSignal[];
  /** «Отчёты подряд» (в наборах tradfi_smart — «стрелки подряд»): сколько отчётов со стрелкой подряд нужно для входа */
  streakUp: string;
  streakDown: string;
  streakMode: 'each' | 'once';
  maxLong: string;
  maxShort: string;
  reverse: boolean;
  /** вход лимитным ордером вместо рынка: на сколько % от цены сигнала; 0 или пусто — по рынку (как в tradfi_smart) */
  limitPct: string;
  /** pullback — на откат (лонг ниже цены сигнала, шорт выше); breakout — по ходу цены (лонг выше, шорт ниже) */
  limitDir: 'pullback' | 'breakout';
  /** сколько часов ордер ждёт исполнения */
  limitTtl: string;
  exits: { long: TradfiExit; short: TradfiExit };
  trend: { long: TradfiTrendSide; short: TradfiTrendSide };
}

export type Cross = 'level' | 'up' | 'down';
export type CrossMetric = 'scalp' | 'local' | 'global';

/** Параметры, как их отдаёт и принимает бэкенд (fee/slip — доли, не проценты). */
export interface Params {
  /** актив (символ ccxt), по которому берутся свечи; в режиме TradFi — «tradfi:<инструмент>» */
  symbol: string;
  /** только режим TradFi: сигналы по стакану, серии, лимиты позиций, выходы и тренд отдельно для лонга и шорта */
  tradfi?: TradfiParams | null;
  /** источник метрик (id из SOURCES) и источник ликвидаций (null = из самого источника) */
  source: string;
  liq_source: string | null;
  side: Side;
  only: Only;
  local_min: number;
  scalp_min: number;
  short_local_max: number;
  short_scalp_max: number;
  /** Deep Global (необязательно): лонг при DG ≥ global_min, шорт при DG ≤ short_global_max; null — не учитывается */
  global_min: number | null;
  short_global_max: number | null;
  confirm: number;
  /** момент входа (только бэктест): level — на каждом подтверждённом отчёте; up / down — один раз при пересечении порога выбранной метрики вверх / вниз */
  long_cross: Cross;
  long_cross_metric: CrossMetric;
  short_cross: Cross;
  short_cross_metric: CrossMetric;
  /** тейки частями: от 1 до 3, доли в сумме 100% */
  tps: TpLevel[];
  /** после первого тейка переносить стоп в цену входа (безубыток) */
  be_after_tp1: boolean;
  /** перенос стопа в цену входа, когда цена ушла в пользу позиции на столько % (не дожидаясь тейка); null — выключено. Только бэктест */
  be_after_move_pct: number | null;
  /** стоп-лосс: % от цены входа или (sl_unit = 'atr') число ATR */
  sl_pct: number;
  /** в чём задан стоп и тейки: pct — % от цены входа, atr — число ATR (sl_pct и «расстояние» тейков читаются как множители ATR на момент входа) */
  sl_unit: 'pct' | 'atr';
  tp_unit: 'pct' | 'atr';
  /** таймфрейм и период ATR (по Уайлдеру): работают, когда стоп или тейки заданы в ATR */
  atr_tf: string;
  atr_period: number;
  /** устарело (размер в BTC); сейчас размер задают депозит, доля и плечо */
  size: number;
  /** начальный депозит, $ */
  deposit: number;
  /** доля текущего депозита в марже сделки, % */
  trade_pct: number;
  leverage: number;
  /** true — сложный процент (доля от текущего баланса), false — фиксированная сумма от начального депозита */
  compound: boolean;
  fee: number;
  slip: number;
  /** фандинг: годовые % (+ лонг платит, шорт получает), период списания в часах и режим (signed — по знаку, cost — платят обе стороны); 0 — не учитывать */
  /** вход лимитным ордером на столько % движения цены от цены сигнала (0 — по рынку), сторона и срок жизни ордера, часов */
  entry_limit_pct: number;
  entry_limit_dir: 'pullback' | 'breakout';
  entry_limit_ttl_h: number;
  /** доборы пирамидинга тоже лимиткой (те же %, направление и срок); работает при включённых пирамидинге и входе лимиткой */
  entry_limit_adds: boolean;
  funding_apr: number;
  funding_period_h: 1 | 2 | 4 | 8 | 12 | 24;
  funding_mode: 'signed' | 'cost';
  cooldown_h: number;
  cool_metric: 'scalp' | 'local' | 'global';
  cool_drop: number | null;
  cool_declines: number | null;
  liq_hours: number | null;
  liq_frac: number;
  liq_pct: number;
  date_from: string | null;
  date_to: string | null;
  /** торговля только по тренду: лонг выше всех выбранных EMA, шорт ниже всех (EMA по свечам таймфрейма trend_tf) */
  trend_enabled: boolean;
  trend_emas: number[];
  trend_tf: string;
  /** пирамидинг: добор в позицию по новым подтверждённым сигналам той же стороны (каждый добор — своя нога со своими тейками и стопом) */
  pyramid_enabled: boolean;
  pyramid_max: number;
  /** размер добора, % депозита */
  pyramid_pct: number;
  pyramid_gap_h: number;
  /** устаревшая общая галочка «только будни» (= обе опции ниже); новые конфиги пишут две опции отдельно */
  weekdays_only: boolean;
  /** не открывать позиции (и доборы, и развороты) по сигналам в выходные: вход только с открытия Токио в понедельник до закрытия Нью-Йорка в пятницу */
  weekend_no_entry: boolean;
  /** закрывать позиции перед выходными: остаток закрывается по рынку к закрытию Нью-Йорка в пятницу */
  weekend_close: boolean;
  /** на столько минут раньше закрытия Нью-Йорка (и запрет входа в эти минуты) */
  friday_close_before_min: number;
  /** закрыть лонг, когда в новом отчёте DS (Scalp) не выше значения; null — не закрывать по DS */
  exit_long_ds: number | null;
  /** закрыть шорт, когда в новом отчёте DS (Scalp) не ниже значения; null — не закрывать по DS */
  exit_short_ds: number | null;
  /** режим входа; в старых сохранённых настройках поля нет — считается «deep» */
  entry_mode: EntryMode;
  /** режим platform: какие индикаторы из загруженного файла брать и пороги Delta Index (пороги Deep Scalp — scalp_min / short_scalp_max) */
  platform_exchange: string;
  platform_tf: string;
  di_min: number | null;
  short_di_max: number | null;
  /** режим coin_index: порог Coin Index (число справа от монеты в блоке Top Coin) */
  coin_index_min: number | null;
  /** режим dual_source: второй источник отчётов и его пороги (лонг — не ниже, шорт — не выше; null — не проверять); окно склейки отчётов двух источников, мин */
  source2: string | null;
  src2_local_min: number | null;
  src2_scalp_min: number | null;
  src2_global_min: number | null;
  src2_short_local_max: number | null;
  src2_short_scalp_max: number | null;
  src2_short_global_max: number | null;
  src2_pair_min: number;
  /** верхняя граница DS (Scalp) для входа в лонг (диапазон «Scalp ≥ … ≤ эта граница»); null — без границы */
  long_scalp_max: number | null;
  /** нижняя граница DS (Scalp) для входа в шорт; null — без границы */
  short_scalp_min: number | null;
  /** закрыть лонг, когда в новом отчёте DS (Scalp) не ниже значения («экстремум» сверху); null — не закрывать */
  exit_long_ds_max: number | null;
  /** закрыть шорт, когда в новом отчёте DS (Scalp) не выше значения («экстремум» снизу); null — не закрывать */
  exit_short_ds_min: number | null;
  /** плечо доборов; null — как у первой ноги */
  pyramid_leverage: number | null;
  /** моделировать ликвидацию: касание цены ликвидации закрывает ногу с потерей всей маржи; поддерживающая маржа — % объёма */
  liquidation_sim: boolean;
  maint_margin_pct: number;
  /** добор только если цена ушла от последнего входа не меньше чем на столько % (0 — не проверять) и куда именно */
  pyramid_move_pct: number;
  pyramid_move_dir: 'any' | 'favor' | 'against';
  /** доборы усредняют одну позицию: тейки и стоп считаются от новой средней цены входа */
  pyramid_avg: boolean;
  /** минимум часов между открытиями позиций */
  signal_gap_h: number;
  /** стоп-лосс не действует, пока метрики удовлетворяют условию входа */
  sl_hold_strong: boolean;
  /** стоп-лосс по маркету: стоп-ордера нет; цена дошла до стопа — ждём следующий отчёт, и если метрики ниже порогов входа, а цена всё ещё за стопом, закрываем по рынку */
  sl_market: boolean;
  /** топ-коины: торговля монетой из блока Top Coin отчёта по сигналу основной стратегии */
  top_enabled: boolean;
  top_side: Side;
  top_tps: TpLevel[];
  top_be_after_tp1: boolean;
  top_sl_pct: number;
  /** размер позиции в долларах */
  top_size: number;
  top_fee: number;
  top_slip: number;
  /** сколько суток после сигнала держим сделку и качаем свечи */
  top_days: number;
  top_min_value: number;
}

export interface SourceInfo {
  id: string;
  label: string;
  file: string;
  exists: boolean;
  count: number;
  first_ts: number | null;
  last_ts: number | null;
  has_liq: boolean;
}

export interface AssetInfo {
  symbol: string;
  /** добавлен из интерфейса (можно убрать) */
  user: boolean;
  count: number;
  first_ts: number | null;
  last_ts: number | null;
  tf: string;
  file: string;
  error: string | null;
}

export interface DataInfo {
  sources: SourceInfo[];
  assets: AssetInfo[];
}

/** Инструмент режима TradFi из базы marketdata.db. */
export interface TradfiInstrument {
  id: string;
  symbol: string;
  label: string;
  coin: string;
  max_leverage: number;
  depths: string[];
  sources: TradfiBookSource[];
  default_source: TradfiBookSource | null;
  timeframes: number[];
  /** первая и последняя минутная свеча, секунды Unix */
  first_ts: number | null;
  last_ts: number | null;
}

export interface TradfiConfig {
  available: boolean;
  /** почему режим выключен (нет базы) */
  reason: string | null;
  instruments: TradfiInstrument[];
}

/** Состояние данных инструмента: по version (меняется с новой получасовкой стакана, не с минутными свечами) страница понимает, что пора пересчитать; candles_until — до какой минуты дошли свечи. */
export interface TradfiStatus {
  instrument: string;
  version: string;
  candles_until: number | null;
  book_until: Partial<Record<TradfiBookSource, number>>;
  now: number;
  /** фоновое обновление базы на сервере (свечи, стакан, L4 из 0xArchive) */
  sync?: { enabled: boolean; reason: string | null; running: boolean; last_tick: number | null; credits: string | null; last_error: string | null; catching_up?: boolean; repairing?: boolean; gaps_left?: number | null; l4: boolean } | null;
}

/** Индикаторы режима PLATFORM, прочитанные сервером из файла path; error — почему лежащий там файл не прочитан. */
export interface PlatformInfo {
  datasets: { exchange: string; tf: string; count: number; first_ts: number; last_ts: number }[];
  loaded_at: number | null;
  filename: string | null;
  skipped: number;
  path: string | null;
  error: string | null;
}

export interface AppConfig {
  defaults: Params;
  platform?: PlatformInfo;
  tradfi?: TradfiConfig;
  exchange: string;
  symbols: string[];
  user_symbols: string[];
  symbol: string;
  tf: string;
  max_bars: number;
  timeframes: Record<string, number[]>;
  data: DataInfo;
}

export type Reason = 'TP' | 'SL' | 'BE' | 'REV' | 'OPEN' | 'TIME' | 'LIQ' | 'WKND' | 'DS';

/** Частичное или финальное закрытие: метка TP1..TP3 / SL / BE / REV / OPEN, доля от исходной позиции (0..1). */
export interface Fill {
  ts: number;
  price: number;
  share: number;
  label: string;
  /** метрики последнего отчёта на момент исполнения */
  metrics?: { dg: number | null; dl: number; ds: number; strong?: boolean } | null;
}

export interface Trade {
  n: number;
  /** ATR (в цене) на момент входа, если стоп или тейки заданы в ATR */
  atr?: number;
  /** вход лимитным ордером: уровень, цена сигнала, сторона и сколько часов ждали исполнения */
  limit?: { level: number; ref: number; dir: 'pullback' | 'breakout'; wait_h: number };
  /** сделка велась со стоп-лоссом по маркету: SL — это закрытие по рынку на отчёте, а не по цене стопа */
  sl_market?: boolean;
  /** фандинг сделки: % от объёма (+ расход) и в долларах */
  funding_pct?: number;
  funding_usd?: number;
  side: 'long' | 'short';
  signal_ts: number;
  entry_ts: number;
  exit_ts: number;
  entry: number;
  exit: number;
  exit_avg: number;
  tp: number;
  tps: number[];
  tp_shares: number[];
  sl: number;
  be: boolean;
  be_ts: number | null;
  tp_hits: number;
  fills: Fill[];
  reason: Reason;
  pnl_pct: number;
  pnl_usd: number;
  /** объём позиции (маржа × плечо) и маржа, $ — только у сделок основной стратегии */
  notional?: number | null;
  margin?: number | null;
  hold_h: number;
  local: number | null;
  scalp: number | null;
  global?: number | null;
  /** режим «Два источника»: метрики второго источника на момент сигнала */
  local2?: number | null;
  scalp2?: number | null;
  global2?: number | null;
  liq_long_k: number | null;
  liq_short_k: number | null;
  /** режим TradFi: какие правила сработали, значения на нужных глубинах, серия отчётов подряд и отношения на всех глубинах */
  tradfi?: { rules: string[]; numbers: number[]; values: { depth: string; value: number | null }[]; ratios: Record<string, number | null>; streak: { length: number | null; need: number | null } };
  /** режим TradFi: в одной минуте были и стоп, и тейк — порядок неизвестен, засчитан худший исход */
  ambiguous?: boolean;
  /** номер ноги позиции (1 — вход, 2+ — доборы), номер позиции и признак добора */
  leg?: number;
  group?: number;
  pyramid?: boolean;
  /** усреднённая позиция: число доборов, первый вход (entry — средняя цена) и сами доборы */
  avg?: boolean;
  adds_n?: number;
  entry_first?: number;
  adds?: { ts: number; price: number; weight: number; signal_ts: number | null }[];
  /** только для сделок по топ-коинам */
  symbol?: string;
  coin?: string;
  top_value?: number | null;
  /** окно ещё не закончилось: сделка может быть не завершена */
  partial?: boolean;
  window_end?: number;
}

export interface Signal {
  ts: number;
  side: 'long' | 'short';
  taken: boolean;
  trend_blocked?: boolean;
  /** почему сигнал не открыл сделку */
  reason?: string | null;
}

/** Серия подтверждена, но вход держат фильтры: waiting — cool (откат метрики) / liq (ликвидации) / trend; lines — что именно не хватает, по-русски. */
export interface PendingSignal {
  ts: number;
  side: 'long' | 'short';
  waiting: ('cool' | 'liq' | 'trend' | 'streak')[];
  lines: string[];
  /** первый отчёт непрерывного ожидания (на графике отмечается только он и самый свежий) */
  run_start?: boolean;
  /** только в ready_now: позиция этой стороны уже открыта, ждём добор */
  add?: boolean;
}

/** Исходы сделок отдельно для будней и выходных (по моменту выхода); entered — число входов по моменту входа. */
export interface WeekdayBucket {
  trades: number;
  reasons: Record<'TP' | 'BE' | 'SL' | 'REV' | 'LIQ' | 'WKND' | 'DS' | 'OPEN', number>;
  pnl_usd: number;
  wins: number;
}
export interface WeekdaySplit {
  weekday: WeekdayBucket;
  weekend: WeekdayBucket;
  entered: { weekday: number; weekend: number };
}

/** Группа сделок по дню недели или сессии: причины выхода, число плюсовых, итог и суммы для profit factor. */
export interface TimeBucket extends WeekdayBucket {
  gross_win: number;
  gross_loss: number;
}
export interface TimeStats {
  entry: { day: TimeBucket[]; session: (TimeBucket & { key: string; name: string; hours: [number, number] })[] };
  exit: { day: TimeBucket[]; session: (TimeBucket & { key: string; name: string; hours: [number, number] })[] };
}

export interface HoldQuantiles {
  n: number;
  median: number | null;
  mean: number | null;
  p90: number | null;
}
/** Как долго держатся позиции: группы по сроку (часы) и сводка (медиана / среднее / p90), корреляция log(срок) с результатом сделки в %. */
export interface HoldStats {
  buckets: (TimeBucket & { label: string; from_h: number; to_h: number | null })[];
  open: number;
  summary: { all: HoldQuantiles; wins: HoldQuantiles; losses: HoldQuantiles; by_reason: Record<string, HoldQuantiles>; corr: number | null };
}

export interface Stats {
  /** фандинг за всё время в $: + уплачено, − получено */
  funding_usd?: number;
  trades: number;
  tp: number;
  sl: number;
  be: number;
  open: number;
  /** закрыто по времени (топ-коины: вышли N суток) */
  time: number;
  rev: number;
  winrate: number;
  total_usd: number;
  avg_pct: number;
  profit_factor: number | null;
  max_dd_usd: number;
  avg_win_usd: number;
  avg_loss_usd: number;
  best_usd: number;
  worst_usd: number;
  max_loss_streak: number;
  exposure_pct: number;
  expectancy_usd: number;
  /** позиций (группа ног) и доборов */
  positions: number;
  adds: number;
  /** годовой Шарп по дневным доходностям; null — мало данных */
  sharpe: number | null;
  return_pct: number | null;
  max_dd_pct: number | null;
  /** просадка с учётом открытых позиций по рыночной цене (плечо, доборы), только в «Всего» */
  max_dd_real_usd?: number;
  max_dd_real_pct?: number;
  min_equity_usd?: number;
  /** закрыто ликвидацией */
  liq?: number;
  /** закрыто в пятницу к концу торговой недели */
  wknd?: number;
  /** закрыто по DS нового отчёта */
  ds?: number;
  /** сколько сделок дошли до 1-го / 2-го / 3-го тейка */
  tp_reach: number[];
}

export interface BacktestResult {
  params: Params;
  symbol: string;
  source: { id: string; label: string; liq_source: string | null };
  warnings: string[];
  range: { first_ts: number; last_ts: number; split_ts: number; candles_last_ts: number };
  stats: { total: Stats; long: Stats; short: Stats; first_half: Stats; second_half: Stats };
  trades: Trade[];
  signals: Signal[];
  signals_truncated: boolean;
  skipped_reasons: Record<string, number>;
  weekday_split: WeekdaySplit;
  time_stats: TimeStats;
  hold_stats: HoldStats;
  pending: PendingSignal[];
  /** что ждёт подтверждения по последнему отчёту прямо сейчас */
  ready_now: PendingSignal[];
  equity: [number, number][];
  monthly: { month: string; trades: number; pnl_usd: number; wins: number }[];
  top: TopSection;
  trend: { enabled: boolean; blocked: number; confirmed: number };
  /** сводка режима Coin Index (null в обычном режиме): монета, порог, сколько отчётов с монетой и сколько проходят порог */
  /** сводка режима «Два источника» (null в остальных): источники, сколько пар отчётов найдено и как фильтр второго источника режет входы основного */
  /** режим platform: по каким индикаторам посчитано */
  platform?: { exchange: string; tf: string; points: number } | null;
  dual: { source: string; source2: string; pair_min: number; primary_reports: number; second_reports: number; pairs: number; unmatched: number; primary_ok: number | null; both_ok: number | null } | null;
  /** режим TradFi: сводка расчёта (правила, стрелки, данные) и «Всего» в цифрах дашборда tradfi_smart */
  tradfi?: TradfiResult | null;
  coin_index: { mode: EntryMode; coin: string; min: number; reports: number; with_coin: number; passing: number; max: number | null; min_seen: number | null; deep_reports: number | null; deep_with_coin: number | null } | null;
}

export interface TradfiResult {
  instrument: string;
  coin: string;
  max_leverage: number;
  depths: string[];
  source: TradfiBookSource;
  rules: { number: number; color: 'up' | 'down'; state: string | null; matches: number; text: string }[];
  required: { up: number | null; down: number | null };
  once: boolean;
  arrows: { up: number; down: number; entries: { up: number; down: number }; blocked: { up: number; down: number }; unknown: number };
  book: { snapshots: number; in_range: number; first_ts: number; last_ts: number };
  missing: number;
  ambiguous: number;
  /** вход лимиткой: настройки и итоги (null — вход по рынку) */
  limit: { pct: number; dir: 'pullback' | 'breakout'; ttl: number; filled: number; unfilled: number; cancelled: number; pending: number } | null;
  total: { trades: number; finalEquity: number; totalReturn: number; maxDrawdown: number; sharpe: number | null; profitFactor: number | null; winRate: number | null };
  liquidation: { long: number; short: number };
  data: { version: string; status: TradfiStatus };
  fee_pct: number;
  /** «сейчас»: последний минутный стакан и ожидаемое к следующему отчёту (null — для периода, закончившегося раньше данных) */
  now: TradfiNow | null;
}

/** Набор из папки presets/<инструмент> на сервере (то, что сохранил tradfi_smart) и итог, который в нём записан. */
export interface TradfiPresetItem {
  file: string;
  name: string;
  /** сохранён с сайта этим пользователем (его можно заменить и удалить); иначе — из tradfi_smart */
  own?: boolean;
  saved_at: string;
  source: TradfiBookSource | null;
  description: string[];
  results: { totalReturn: number | null; finalEquity: number | null; trades: number | null; winRate: number | null; sharpe: number | null; profitFactor: number | string | null; maxDrawdown: number | null; liquidations: number | null } | null;
  from: string | null;
  to: string | null;
}
export interface TradfiPresetList { dir: string; exists: boolean; presets: TradfiPresetItem[] }

/** Сигналы TradFi в Telegram: что отслеживается и как идёт отправка. */
export interface TradfiSignalSub {
  id: number;
  name: string;
  instrument: string;
  coin: string;
  paused: boolean;
  closed: number;
  wins: number;
  pnl: number;
  open: number;
  queued: number;
  /** почему сигналов не будет (расчёт невозможен) */
  problem: string | null;
  /** последняя ошибка отправки по этому конфигу */
  error: string | null;
  created: number;
  /** автоторговля по биржам: открывать по сигналам, база размера, своя доля и плечо (null — как в конфиге) */
  auto: Record<string, TradfiAutoEx>;
  /** открытые на биржах сделки: статус на каждой бирже (pending / opening / open / closing …) */
  trades: { time: number; side: 'long' | 'short'; ex: Record<string, string>; closed: boolean }[];
  /** тикер инструмента на каждой бирже (null — на бирже его нет) */
  tickers: Record<string, string | null>;
}
export interface TradfiAutoEx { open: boolean; base: 'config' | 'account'; trade_pct: number | null; leverage: number | null; stack: number; foreign: boolean }
export interface TradfiExchange { name: string; label: string; connected: boolean; testnet: boolean; net: string | null; copy?: boolean }
export interface TradfiTickerCheck { ok: boolean | null; symbol?: string; price?: number | null; max_leverage?: number | null; note?: string }
export interface TradfiTickers {
  exchanges: TradfiExchange[];
  rows: { instrument: string; coin: string; ex: Record<string, { ticker: string | null; check: TradfiTickerCheck | null }> }[];
}
export interface TradfiSignals {
  enabled: boolean;
  /** почему отправка не работает на сервере (нет SIGNALBOT_TOKEN, выключено, другой сервер уже шлёт) */
  problem: string | null;
  bot: string | null;
  telegram: boolean;
  max: number;
  errors: string[];
  subs: TradfiSignalSub[];
  /** автоторговля не выключена на сервере (TRADFI_AUTOTRADE) */
  auto_enabled: boolean;
  exchanges: TradfiExchange[];
}

export interface TradfiNow {
  latest: { at: number; ratios: (number | null)[]; ok: boolean[] } | null;
  preview: {
    /** конец идущей получасовки (мс) и время снимка, по которому посчитаны значения */
    time: number;
    at: number;
    minutes: number;
    averaged: boolean;
    ratios: (number | null)[];
    ok: boolean[];
    pending: { color: 'up' | 'down'; side: 'long' | 'short'; rules: string[]; entry: boolean; trend: boolean; length: number; need: number | null; text: string }[];
  } | null;
}

export interface TopSkipped {
  ts: number;
  side: 'long' | 'short';
  coin: string | null;
  symbol: string | null;
  reason: string;
  pending?: boolean;
}

export interface TopPendingItem {
  symbol: string;
  from: number;
  to: number;
}

export type TopSection =
  | { enabled: false }
  | {
      enabled: true;
      stats: Stats;
      trades: Trade[];
      by_coin: { symbol: string; coin: string; trades: number; wins: number; pnl_usd: number }[];
      skipped: TopSkipped[];
      skipped_total: number;
      equity: [number, number][];
      pending: { symbols: number; windows: number; requests: number; items: TopPendingItem[] };
    };

export interface CandlesResponse {
  tf: number;
  truncated: boolean;
  bars: [number, number, number, number, number][];
}

/** 'auto' — бэкенд подбирает ТФ под масштаб; число — фиксированный ТФ в секундах */
export type TfMode = 'auto' | number;

/** Что хранится на сервере (backend/data/ui_state.json): последний выбор и настройки по каждой связке «источник + актив». */
export interface Profile {
  params: Partial<Params>;
  tf: TfMode;
}

export interface UiState {
  version?: number;
  last?: { source?: string; symbol?: string };
  /** последние выбранные связки в обычных режимах и в режиме TradFi: по ним переключается «Вход по» */
  last_regular?: { source?: string; symbol?: string };
  last_tradfi?: { source?: string; symbol?: string };
  /** пересчитывать страницу автоматически, когда в базу пришла новая получасовка стакана (режим TradFi) */
  tradfi_auto?: boolean;
  profiles?: Record<string, Profile>;
}

/** Фоновая загрузка свечей актива. */
export interface Job {
  id: number;
  symbol: string;
  /** candles — свечи актива, top — окна свечей топ-коинов */
  kind: 'candles' | 'top';
  label: string;
  /** для top: сколько монет всего / готово */
  total: number;
  done: number;
  /** задача завершена, но часть работы не удалась */
  warning: string | null;
  status: 'queued' | 'running' | 'done' | 'error';
  count: number;
  last_ts: number | null;
  error: string | null;
  created_at: number;
  started_at: number | null;
  finished_at: number | null;
  /** пользователь уже закрыл уведомление о завершении */
  acked: boolean;
}

/** Последний отчёт источника. */
export interface LatestReport {
  ts: number;
  dg: number | null;
  dl: number;
  ds: number;
  top_coin: string | null;
  top_value: number | null;
  liq_long_k: number | null;
  liq_short_k: number | null;
}

export interface LatestSource {
  id: string;
  label: string;
  report: LatestReport | null;
}

/** Подгрузка новых сообщений Telegram на сервере. Время — секунды (unix). */
export interface SyncSource {
  id: string;
  label: string;
  chat: string;
  status: 'idle' | 'running' | 'ok' | 'error';
  last_run: number | null;
  last_ok: number | null;
  added: number;
  added_total: number;
  error: string | null;
}

export interface SyncStatus {
  enabled: boolean;
  reason: string | null;
  running: boolean;
  interval_min: number;
  /** расписание подгрузки словами («в :02 и :32 каждого часа (UTC)»), если задано; иначе подгрузка по периоду */
  schedule?: string | null;
  next_run: number | null;
  sources: SyncSource[];
  /** подгрузка свечей по расписанию */
  candles?: { enabled: boolean; reason: string | null; interval_min: number; next_run: number | null; symbols: { symbol: string; status: string; last_ok: number | null; error: string | null }[] };
}

export interface AddAssetResult {
  symbol: string;
  added: boolean;
  job: Job | null;
}

/** Монте-Карло по сделкам стратегии. Доли — в процентах; fan — перцентили капитала (в долях депозита) по ходу серии сделок. */
export interface MonteCarlo {
  runs: number;
  mode: 'shuffle' | 'bootstrap';
  trades: number;
  compound: boolean;
  final_pct: Record<'5' | '25' | '50' | '75' | '95' | 'mean', number>;
  max_dd_pct: Record<'5' | '25' | '50' | '75' | '95' | 'mean', number>;
  prob_loss_pct: number;
  prob_ruin_pct: number;
  prob_dd_pct: Record<string, number>;
  actual: { final_pct: number; max_dd_pct: number };
  fan: { n: number; '5': number; '25': number; '50': number; '75': number; '95': number }[];
}

/** Сохранённый прогон: параметры + ключевые цифры на момент сохранения (результат при загрузке пересчитывается заново). */
export interface RunSummary {
  trades: number;
  total_usd: number;
  return_pct: number | null;
  sharpe: number | null;
  max_dd_pct: number | null;
  winrate: number;
  profit_factor: number | null;
  symbol: string;
  source: string;
  first_ts: number;
  last_ts: number;
}

export interface SavedRun {
  id: number;
  name: string;
  params: Partial<Params>;
  tf: TfMode;
  summary: RunSummary;
  created: number;
}

/** Мониторинг: расчётная открытая позиция стратегии (по свечам Binance), не позиция на бирже. */
export interface MonitorLeg {
  leg: number;
  kind: string;
  adds_n: number;
  entry_ts: number;
  entry: number;
  notional: number;
  margin: number;
  leverage: number;
  tps: { n: number; price: number; hit: boolean; share: number }[];
  stop: number;
  stop_kind: 'SL' | 'БУ';
  stop_market?: boolean;                   // «стоп-лосс по маркету»: стоп-ордера нет, позицию закрывает бот на отчёте ниже порогов, если цена за стопом
  stop_held?: boolean;                     // «не ставить SL, пока метрики сильны»: стопа сейчас нет (ни в расчёте, ни на бирже)
  tp_hits: number;
  liq_price: number | null;
  to_stop_pct: number | null;
  to_next_tp_pct: number | null;
  move_pct: number | null;
  pnl_usd: number;
  pnl_pct: number;
  signal_ts: number;
  fills: Fill[];
  metrics_at_entry: { dg: number | null; dl: number | null; ds: number | null };
}

export interface MonitorPositionSummary {
  side: 'long' | 'short';
  opened_ts: number;
  hold_h: number;
  notional: number;
  margin: number;
  avg_entry: number;
  pnl_usd: number;
  pnl_pct_deposit: number | null;
  pnl_pct_margin: number | null;
  deadline_ts: number | null;
  legs_n?: number;
  /** цена уже за оценочной ценой ликвидации */
  danger?: boolean;
  /** только в подробностях */
  legs?: MonitorLeg[];
}

/** Стратегия (конфиг бота) в мониторинге. В списке — краткий вид, в подробностях (detail) — ещё статистика, история, параметры и журнал. */
export interface MonitorEntry {
  name: string;
  title?: string;
  /** 'tradfi' — конфиг TradFi (расчёт по его настройкам; управление в панели TradFi), config_id у него null */
  kind?: 'tradfi';
  tradfi_id?: number;
  /** биржи, на которых включена автоторговля конфига TradFi */
  auto_ex?: string[];
  /** сделки конфига TradFi на биржах: статус на каждой бирже */
  exchange_trades?: { time: number; side: 'long' | 'short'; ex: Record<string, string>; closed: boolean }[];
  /** выход каждой стороны конфига TradFi одной строкой */
  plan?: { long: string; short: string };
  config_id: number | null;
  symbol: string | null;
  source?: string;
  tf?: string;
  baseline?: boolean;
  alerts?: number;
  created?: number;
  auto: { open: boolean; manage: boolean; base?: 'config' | 'account' } | null;
  /** Автомод и собственные настройки конфига для каждой биржи (Hyperliquid — то же, что auto). */
  ex?: Record<ExchangeName, ExchangeCfg>;
  pending_entries?: Partial<Record<ExchangeName, { side: 'long' | 'short'; mode: 'pullback' | 'breakout'; level: number; order_id: string | null; expires: number; pyramid?: number; leg?: number | null }>>;
  catchup?: { on: boolean; age_min: number; move_pct: number; armed: boolean };
  pending_entry?: { side: 'long' | 'short'; mode: 'pullback' | 'breakout'; level: number; ref: number; order_id: string | null; expires: number } | null;
  paused: boolean;
  error?: string | null;
  price?: number | null;
  candle_ts?: number | null;
  report?: { ts: number; dg: number | null; dl: number; ds: number } | null;
  ready_now?: PendingSignal[];
  recent?: { side: 'long' | 'short'; entry_ts: number; exit_ts: number; reason: Reason; pnl_usd: number; pnl_pct: number; hold_h: number }[];
  settings?: { sl_pct: number; sl_unit?: 'pct' | 'atr'; tp_unit?: 'pct' | 'atr'; atr_tf?: string; atr_period?: number; tps: TpLevel[]; be_after_tp1: boolean; leverage: number; pyramid_leverage: number | null; trade_pct: number; pyramid_enabled: boolean; pyramid_pct?: number | null; deposit: number; liquidation_sim: boolean; weekdays_only: boolean; side: Side;
    entry_limit_pct?: number; entry_limit_dir?: 'pullback' | 'breakout'; entry_limit_ttl_h?: number; entry_limit_adds?: boolean };
  position: MonitorPositionSummary | null;
  stats?: Record<string, number | null>;
  params?: Record<string, unknown>;
  history?: { n: number; side: 'long' | 'short'; leg: number; entry_ts: number; entry: number; exit_ts: number; exit: number; reason: Reason; tp_hits: number; pnl_pct: number; pnl_usd: number; hold_h: number; fills: Fill[] }[];
  log?: AutoLogItem[];
}

export interface AutoLogItem {
  id: number;
  config_id: number | null;
  ts: number;
  kind: string;
  symbol: string | null;
  side: string | null;
  status: string;
  details: Record<string, unknown>;
}

/** Биржа / аккаунт для торговли: «hyperliquid» (первый аккаунт), «hyperliquid2», «hyperliquid3» … (дополнительные аккаунты Hyperliquid), «bybit», «upscale», «blofin». */
export type ExchangeName = 'hyperliquid' | `hyperliquid${number}` | 'bybit' | 'upscale' | 'blofin';

/** Настройки конфига ТОЛЬКО для биржи (поверх параметров конфига): размер входа и вход лимитным ордером. Нет ключа — берётся из конфига. */
export interface ExchangeOverrides {
  trade_pct?: number;
  leverage?: number;
  pyramid_pct?: number;
  pyramid_leverage?: number;
  entry_limit_pct?: number;
  entry_limit_dir?: 'pullback' | 'breakout';
  entry_limit_ttl_h?: number;
}

export interface ExchangeCfg { open: boolean; manage: boolean; base: 'config' | 'account'; over: ExchangeOverrides }

export interface ExchangeInfo {
  name: string;
  real: boolean;
  testnet: boolean;
  min_notional: number;
  label?: string;
  net?: 'live' | 'testnet' | 'demo' | 'real' | 'tournament';
  copy?: boolean;                          // BloFin: ключ счёта лид-трейдера Copy Trading — сделки копируют подписчики
}

/** Подключённый счёт на бирже: кто подключён (адрес маскируется, ключ наружу не отдаётся), баланс, позиции, открытые ордера, последние исполнения. */
/** Реальная позиция на счёте биржи. */
export interface ExchangePosition { symbol: string; side: 'long' | 'short'; size: number; entry: number | null; mark: number | null; liq: number | null; pnl_usd: number | null; leverage: number | null; margin: number | null; notional: number | null }

export interface ExchangeAccount {
  connected: boolean;
  exchange: ExchangeInfo;
  wallet: string | null;                   // адрес кошелька (Hyperliquid), API-ключ (Bybit, BloFin) или идентификатор счёта (Upscale), усечённый
  agent: string | null;
  net?: string | null;                     // Bybit: live / testnet / demo; Upscale: тип счёта demo / real / tournament; BloFin: live / demo
  created: number | null;
  verified: number | null;
  error: string | null;
  account: { equity?: number | null; free?: number | null; used?: number | null };
  positions: ExchangePosition[];
  orders: { symbol: string; side: string; type: string; amount: number | null; price: number | null; trigger: number | null; reduce_only: boolean; ts: number | null }[];
  fills: { symbol: string; side: string; amount: number | null; price: number | null; fee: number | null; pnl: string | null; ts: number | null }[];
}

export interface MonitorResponse {
  entries: MonitorEntry[];
  /** конфиги TradFi пользователя (расчёт по их настройкам) */
  tradfi?: MonitorEntry[];
  log: AutoLogItem[];
  exchange: ExchangeInfo;
  account?: { equity: number | null; free: number | null } | null;
  exchanges?: Record<ExchangeName, ExchangeInfo>;
  accounts?: Record<ExchangeName, { equity: number | null; free: number | null } | null>;
  bot?: { state: 'ok' | 'dead' | 'stalled' | 'unknown'; alive_age_s: number | null; cycle_age_s: number | null; dead_min: number; stall_min: number };
  data: { source: string; now: number };
}

export interface WfStats { trades: number; total_usd: number; winrate: number; profit_factor: number | null; sharpe: number | null; max_dd_usd: number; return_pct: number | null }
export interface WfFold { train: [string, string]; test: [string, string]; chosen: Record<string, number> | null; train_stats: WfStats | null; test_stats: WfStats | null; base_test_stats: WfStats | null }
export interface WalkForward {
  folds: WfFold[];
  summary: { folds: number; folds_with_choice: number; oos_total_usd: number; oos_trades: number; is_total_usd: number; base_oos_total_usd: number; profitable_folds: number; efficiency: number | null; metric: string; grid_size: number; runs: number };
  oos_curve: [number, number][];
  stability: { values: Record<string, number>; times: number }[];
  verdict: string;
}

export interface PfItem { id: number; name: string; symbol: string | null; paused: boolean; included: boolean; error: string | null; trade_pct?: number; leverage?: number; cfg_trade_pct?: number; cfg_leverage?: number; overridden?: boolean; liq_sim?: boolean; compound?: boolean; cfg_compound?: boolean; deposit?: number; trades?: number; winrate?: number | null; profit_factor?: number | null; total_usd?: number | null; return_pct?: number | null; sharpe?: number | null; max_dd_usd?: number; max_dd_pct?: number; max_dd_real_pct?: number | null; max_dd_real_usd?: number | null; curve?: [number, number][]; skipped_margin?: number; skipped_pause?: number }

/** Защита портфеля: пауза стороны после серии убытков — N убыточных закрытий за окно (ч) -> пауза (ч). */
export interface SidePauseRule { losses: number; window_h: number; pause_h: number }

/** Настройки портфеля пользователя (хранятся на сервере): период, отключённые стратегии, общий депозит, сложный процент, размеры «что если», защита. */
export interface PortfolioPrefs {
  exclude: number[]; total_deposit: number | null; compound: boolean | null; sizing: Record<string, { trade_pct?: number; leverage?: number }>;
  margin_cap_pct: number | null; side_pause: SidePauseRule | null; date_from: string | null; date_to: string | null;
}

export interface PortfolioGuardsResult {
  margin_cap_pct: number | null; side_pause: SidePauseRule | null; skipped: { margin: number; margin_add: number; side_pause: number }; skipped_total: number;
  pauses: { side: 'long' | 'short'; from_ts: number; until_ts: number }[]; pauses_n: { long: number; short: number };
  last_skipped: { ts: number; id: number; side: 'long' | 'short'; reason: 'margin' | 'margin_add' | 'side_pause'; name: string | null }[];
}

export interface Portfolio {
  items: PfItem[];
  portfolio: { strategies: number; deposit: number; balance: number; joint: boolean; total_usd: number; return_pct: number | null; max_dd_usd: number; max_dd_pct: number; max_dd_real_usd: number | null; max_dd_real_pct: number | null; min_equity_usd: number | null; max_dd_real_ts: number | null; curve: [number, number][]; curve_mtm?: [number, number][]; open_pnl_usd?: number | null; trades: number; best: string | null; worst: string | null;
    peak_margin: number; peak_margin_pct: number | null; peak_margin_ts: number | null; peak_util_pct: number; peak_util_ts: number | null; peak_util_margin: number; peak_util_balance: number;
    period: { date_from: string | null; date_to: string | null; from_ts: number | null; to_ts: number | null; open_at_end: number } | null; guards: PortfolioGuardsResult | null };
  correlation: { ids: number[]; names: string[]; matrix: (number | null)[][]; days: number | null; note: string | null };
  exposure: { symbols: { asset: string; long: number; short: number; net: number; gross: number; margin: number; configs: { name: string; side: string }[] }[]; gross: number; net: number; margin: number; balance: number; leverage: number | null; margin_pct: number | null; warnings: string[]; real?: { equity: number; gross: number; leverage: number | null } };
  settings: PortfolioPrefs;
}
