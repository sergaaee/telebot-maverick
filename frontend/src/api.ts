import type { TradfiPresetList, TradfiSignals, TradfiStatus, TradfiTickers, ExchangeAccount, ExchangeInfo, ExchangeName, ExchangeOverrides, AddAssetResult, AppConfig, BacktestResult, CandlesResponse, Job, LatestSource, MonitorEntry, MonitorResponse, MonteCarlo, Params, Portfolio, PortfolioPrefs, RunSummary, SavedRun, SyncStatus, TfMode, UiState, WalkForward } from './types';

const BASE = (import.meta.env.VITE_API_URL as string | undefined) ?? '';

/** Событие «сессия закончилась»: корневой компонент возвращает пользователя на экран входа. */
export const UNAUTH_EVENT = 'mav-unauth';

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  // служебный заголовок — защита от CSRF (межсайтовая форма не может его отправить); cookie сессии уходит автоматически
  const res = await fetch(BASE + path, { ...init, credentials: 'include', headers: { 'X-Maverick': '1', ...(init?.headers ?? {}) } });
  if (res.status === 401 && !path.startsWith('/api/auth/')) window.dispatchEvent(new Event(UNAUTH_EVENT));
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const j = await res.json();
      detail = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail);
    } catch {
      /* тело не JSON */
    }
    throw new Error(detail || `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}

export interface Me {
  login: string;
  is_admin: boolean;
  telegram: boolean;
  telegram_name: string | null;
}
export interface MeResponse {
  auth_enabled: boolean;
  user: Me;
  bot_username: string | null;
}

export const getAuthStatus = () => request<{ auth_enabled: boolean; users_exist: boolean }>('/api/auth/status');
export const getMe = () => request<MeResponse>('/api/auth/me');
export const login = (login: string, password: string) =>
  request<{ user: Me; bot_username: string | null }>('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ login, password }),
  });
export const logout = () => request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' });
export const telegramLinkCode = () => request<{ code: string; ttl_min: number; bot_username: string | null }>('/api/me/telegram/link-code', { method: 'POST' });
export const telegramUnlink = () => request<{ ok: boolean }>('/api/me/telegram', { method: 'DELETE' });

export const getConfig = () => request<AppConfig>('/api/config');

/** Режим TradFi: наборы tradfi_smart инструмента из папки на сервере (TRADFI_PRESETS) и содержимое одного набора. */
export const getTradfiPresets = (instrument: string) => request<TradfiPresetList>(`/api/tradfi/presets?instrument=${encodeURIComponent(instrument)}`);
/** Сохранить набор с сайта в библиотеку на сервере (presets/<инструмент>/<имя>.json) и удалить свой набор. */
export const saveTradfiPreset = (instrument: string, name: string, preset: Record<string, unknown>, overwrite = false) =>
  request<{ file: string; dir: string; presets: TradfiPresetList['presets'] }>(`/api/tradfi/presets/${encodeURIComponent(instrument)}`, json('POST', { name, preset, overwrite }));
export const deleteTradfiPreset = (instrument: string, file: string) => request<{ presets: TradfiPresetList['presets'] }>(`/api/tradfi/presets/${encodeURIComponent(instrument)}/${encodeURIComponent(file)}`, { method: 'DELETE' });
export const getTradfiPreset = (instrument: string, file: string) => request<Record<string, unknown>>(`/api/tradfi/presets/${encodeURIComponent(instrument)}/${encodeURIComponent(file)}`);

/** Режим TradFi: версия данных инструмента и до какого момента дошли свечи и стакан. */
export const getTradfiStatus = (instrument: string) => request<TradfiStatus>(`/api/tradfi/status?instrument=${encodeURIComponent(instrument)}`);

/** Сигналы TradFi в Telegram: список отслеживаемых конфигов, включение по настройкам бэктеста, пауза, удаление, пример и проверка связи. */
const json = (method: string, body?: unknown): RequestInit => ({ method, headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) });
export const getTradfiSignals = () => request<TradfiSignals>('/api/tradfi/signals');
/** Настройки отслеживаемого конфига TradFi (тело бэктеста): чтобы применить их на странице бэктеста. */
export const getTradfiSignalConfig = (id: number) => request<{ name: string; instrument: string; params: Record<string, unknown> }>(`/api/tradfi/signals/${id}/config`);
export const addTradfiSignal = (name: string, params: Params) => request<TradfiSignals & { id: number }>('/api/tradfi/signals', json('POST', { name, params }));
export const pauseTradfiSignal = (id: number, paused: boolean) => request<TradfiSignals>(`/api/tradfi/signals/${id}`, json('PUT', { paused }));
export const removeTradfiSignal = (id: number, force = false) => request<TradfiSignals>(`/api/tradfi/signals/${id}${force ? '?force=true' : ''}`, { method: 'DELETE' });
/** Автоторговля конфига на одной бирже: любое из полей можно не передавать (null в trade_pct и leverage — «как в конфиге»). */
export const setTradfiAuto = (id: number, body: { exchange: string; open?: boolean; base?: 'config' | 'account'; trade_pct?: number | null; leverage?: number | null }) => request<TradfiSignals>(`/api/tradfi/signals/${id}/auto`, json('PUT', body));
export const getTradfiTickers = (check: boolean) => request<TradfiTickers>(`/api/tradfi/tickers${check ? '?check=true' : ''}`);
export const exampleTradfiSignal = (id: number) => request<TradfiSignals & { sent: number }>(`/api/tradfi/signals/${id}/example`, { method: 'POST' });
export const testTradfiSignals = () => request<TradfiSignals>('/api/tradfi/signals/test', { method: 'POST' });

export const runBacktest = (p: Params) =>
  request<BacktestResult>('/api/backtest', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(p),
  });

export const getCandles = (symbol: string, startSec?: number, endSec?: number, tfSec?: number, maxBars?: number) => {
  const q = new URLSearchParams({ symbol });
  if (tfSec != null) q.set('tf', String(tfSec));
  if (maxBars != null) q.set('max_bars', String(maxBars));
  if (startSec != null) q.set('start', String(Math.floor(startSec * 1000)));
  if (endSec != null) q.set('end', String(Math.ceil(endSec * 1000)));
  return request<CandlesResponse>('/api/candles?' + q.toString());
};

/** Ставит загрузку свечей в фон и сразу возвращается; ход и завершение — через getJobs(). */
export const refreshCandles = (symbol: string) =>
  request<{ job: Job; created: boolean }>('/api/candles/refresh?' + new URLSearchParams({ symbol }).toString(), { method: 'POST' });

/** Ставит в фон загрузку недостающих окон свечей топ-коинов (момент сигнала + N суток) для текущих параметров. */
export const downloadTop = (p: Params) =>
  request<{ job: Job | null; created: boolean; windows: number }>('/api/top/download', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(p),
  });

export const addAsset = (symbol: string) =>
  request<AddAssetResult>('/api/assets', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ symbol }),
  });

export const removeAsset = (symbol: string) =>
  request<{ ok: boolean }>('/api/assets?' + new URLSearchParams({ symbol }).toString(), { method: 'DELETE' });

export const getJobs = () => request<{ jobs: Job[] }>('/api/jobs').then((r) => r.jobs);

export const ackJob = (id: number) => request<Job>(`/api/jobs/${id}/ack`, { method: 'POST' });

export const getLatest = () => request<{ sources: LatestSource[] }>('/api/latest').then((r) => r.sources);

export const getSync = () => request<SyncStatus>('/api/sync');

/** Подгрузить новые сообщения Telegram сейчас, не дожидаясь срока. */
export const runSync = () => request<SyncStatus & { started: boolean }>('/api/sync/run', { method: 'POST' });

export const getUiState = () => request<UiState>('/api/ui-state');

export const putUiState = (state: UiState, keepalive = false) =>
  request<{ ok: boolean }>('/api/ui-state', {
    method: 'PUT',
    keepalive,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(state),
  });

export const runMonteCarlo = (p: Params, runs: number, mode: MonteCarlo['mode']) =>
  request<MonteCarlo>('/api/montecarlo', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...p, runs, mode }),
  });

export const listRuns = () => request<{ runs: SavedRun[] }>('/api/runs').then((r) => r.runs);

export const saveRun = (name: string, params: Params, tf: TfMode, summary: RunSummary) =>
  request<SavedRun>('/api/runs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, params, tf, summary }),
  });

export const deleteRun = (id: number) => request<{ ok: boolean }>(`/api/runs/${id}`, { method: 'DELETE' });

export const getMonitor = () =>
  request<MonitorResponse>('/api/monitor', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}) });

export const getMonitorDetail = (id: number) => request<MonitorEntry>(`/api/monitor/configs/${id}`);
export const getTradfiMonitorDetail = (id: number) => request<MonitorEntry>(`/api/monitor/tradfi/${id}`);

export const pauseConfig = (id: number, paused: boolean) =>
  request<{ paused: boolean }>(`/api/monitor/configs/${id}/pause`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ paused }) });

export const renameConfig = (id: number, name: string) =>
  request<{ name: string }>(`/api/monitor/configs/${id}/name`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }) });

export const deleteConfig = (id: number) => request<{ ok: boolean }>(`/api/monitor/configs/${id}`, { method: 'DELETE' });

export interface ImportedConfig { id: number; name: string; created: boolean; ignored: string[] }
export interface ImportConfigsResult { added: ImportedConfig[]; errors: { name: string; error: string }[] }
/** Добавить конфиги бота с сайта: text — JSON (один конфиг, список или пакет); name — имя (для одного конфига); replace — заменить конфиг с тем же именем. */
export const importBotConfigs = (text: string, opts: { name?: string; replace?: boolean } = {}) =>
  request<ImportConfigsResult>('/api/monitor/configs/import', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text, name: opts.name?.trim() || null, replace: !!opts.replace }) });

export const exportBotConfig = (id: number) => request<Record<string, unknown>>(`/api/monitor/configs/${id}/export`);

export const setAuto = (configId: number, patch: { open?: boolean; manage?: boolean; base?: 'config' | 'account' }, exchange: ExchangeName = 'hyperliquid') =>
  request<{ auto: { open: boolean; manage: boolean; base: 'config' | 'account' } }>(`/api/monitor/configs/${configId}/auto`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ...patch, exchange }) });

/** Настройки конфига для одной биржи; null у ключа — убрать настройку (брать из конфига). */
export const setExchangeOver = (configId: number, exchange: ExchangeName, patch: { [K in keyof ExchangeOverrides]?: ExchangeOverrides[K] | null }) =>
  request<{ over: ExchangeOverrides; exchange: ExchangeName }>(`/api/monitor/configs/${configId}/exchange/${exchange}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch) });

export const autoOffAll = () => request<{ disabled: number }>('/api/monitor/auto/off', { method: 'POST' });

export const openTestPosition = (side: 'long' | 'short', exchange: ExchangeName = 'hyperliquid') =>
  request<{ status: string; result: Record<string, unknown>; margin: number; leverage: number; notional: number; exchange: ExchangeInfo }>('/api/trading/test-position', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ confirm: true, side, usd: 1, exchange }),
  });

export const closeTestPosition = (exchange: ExchangeName = 'hyperliquid') =>
  request<{ status: string; result: Record<string, unknown>; exchange: ExchangeInfo }>('/api/trading/test-position/close', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ exchange }) });

/** Закрыть по рынку любую позицию на счёте биржи (share — доля позиции, 1 — целиком). */
export const closeExchangePosition = (exchange: ExchangeName, symbol: string, side: 'long' | 'short', share: number) =>
  request<{ status: string; symbol: string; side: string; share: number; result: { note?: string; closed?: number }; exchange: ExchangeInfo }>('/api/trading/close-position', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ confirm: true, exchange, symbol, side, share }),
  });

export const getExchangeAccount = (exchange: ExchangeName = 'hyperliquid') => request<ExchangeAccount>(`/api/exchange/account?exchange=${exchange}`);

export const disconnectExchange = (exchange: ExchangeName = 'hyperliquid') => request<{ removed: boolean }>(`/api/exchange/account?exchange=${exchange}`, { method: 'DELETE' });

export const panicStop = () =>
  request<{ auto_off: number; closed: unknown[]; cancelled: number; errors: string[] }>('/api/panic', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ confirm: true }) });

export interface WfRequest { grid: { param: string; values: number[] }[]; train_days: number; test_days: number; step_days?: number | null; metric: string; min_trades: number }
export const runWalkForward = (p: Params, wf: WfRequest) =>
  request<WalkForward>('/api/walkforward', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ...p, ...wf }) });

export const getPortfolio = () => request<Portfolio>('/api/portfolio', { method: 'POST' });

export const getDigest = () => request<{ mode: 'off' | 'daily' | 'weekly'; telegram: boolean; hour_utc: number }>('/api/digest');
export const setDigest = (mode: string) => request<{ mode: string }>('/api/digest', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode }) });

export const savePortfolioPrefs = (patch: Partial<PortfolioPrefs>) =>
  request<PortfolioPrefs>('/api/portfolio/prefs', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch) });

export const setSizing = (configId: number, patch: { trade_pct?: number; leverage?: number; pyramid_pct?: number; pyramid_leverage?: number | null }) =>
  request<{ sizing: { trade_pct: number; leverage: number; pyramid_pct: number | null; pyramid_leverage: number | null } }>(`/api/monitor/configs/${configId}/sizing`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch) });

export const setCatchup = (configId: number, patch: { on?: boolean; age_min?: number; move_pct?: number }) =>
  request<{ catchup: { on: boolean; age_min: number; move_pct: number; armed: boolean } }>(`/api/monitor/configs/${configId}/catchup`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch) });
