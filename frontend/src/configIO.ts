import { isTradfiPreset, normalizeTradfi, presetToParams } from './tradfi';
import type { Params, TfMode } from './types';

export const CONFIG_FORMAT = 'maverick-config';
/** Куда страница мониторинга кладёт конфиг, который нужно открыть на странице бэктеста (sessionStorage, текст конфига Maverick); бэктест применяет его при загрузке и удаляет. */
export const PENDING_CONFIG_KEY = 'mav-apply-config';
/** Конфиг Maverick (JSON-текст для onImportConfig) из настроек, как их отдаёт сервер. */
export const configText = (params: unknown) => JSON.stringify({ format: CONFIG_FORMAT, version: 1, tf: 'auto', params });

/** Полный конфиг для переноса: все параметры (включая источник, актив и ТФ графика) одним JSON. */
export function exportConfig(p: Params, tf: TfMode): string {
  return JSON.stringify({ format: CONFIG_FORMAT, version: 1, exported_at: new Date().toISOString(), tf, params: { ...p, date_from: p.date_from ?? null, date_to: p.date_to ?? null } }, null, 2);
}

export function configFileName(p: Params): string {
  return `maverick-config_${p.source}_${p.symbol.replace(/[^A-Za-z0-9]+/g, '-')}.json`;
}

/** параметры, у которых null означает «выключено», даже если в .env задано значение */
const NULLABLE = new Set(['pyramid_leverage', 'only', 'global_min', 'short_global_max', 'liq_source', 'cool_drop', 'cool_declines', 'liq_hours', 'exit_long_ds', 'exit_short_ds', 'coin_index_min', 'source2', 'src2_local_min', 'src2_scalp_min', 'src2_global_min', 'src2_short_local_max', 'src2_short_scalp_max', 'src2_short_global_max', 'long_scalp_max', 'short_scalp_min', 'exit_long_ds_max', 'exit_short_ds_min', 'be_after_move_pct', 'di_min', 'short_di_max', 'date_from', 'date_to']);

/** Возможности, появившиеся позже: в старом конфиге их нет, и они ДОЛЖНЫ быть выключены (а не браться из умолчаний .env), чтобы результат не менялся. */
export const LEGACY_OFF = { pyramid_enabled: false, pyramid_avg: false, signal_gap_h: 0, sl_hold_strong: false, sl_market: false, pyramid_move_pct: 0, pyramid_move_dir: 'any', pyramid_leverage: null, liquidation_sim: false, weekdays_only: false, weekend_no_entry: false, weekend_close: false, friday_close_before_min: 0, exit_long_ds: null, exit_short_ds: null, entry_mode: 'deep', coin_index_min: null, source2: null, src2_local_min: null, src2_scalp_min: null, src2_global_min: null, src2_short_local_max: null, src2_short_scalp_max: null, src2_short_global_max: null, src2_pair_min: 15, long_scalp_max: null, short_scalp_min: null, exit_long_ds_max: null, exit_short_ds_min: null, global_min: null, short_global_max: null, entry_limit_pct: 0, entry_limit_dir: 'pullback', entry_limit_ttl_h: 4, entry_limit_adds: false, funding_apr: 0, funding_period_h: 8, funding_mode: 'signed', be_after_move_pct: null, sl_unit: 'pct', tp_unit: 'pct', long_cross: 'level', short_cross: 'level' } as const;

const kind = (v: unknown) => (Array.isArray(v) ? 'array' : v === null ? 'null' : typeof v);

/**
 * Разбирает вставленный конфиг (файл или текст). Принимает как обёртку {format, params, tf}, так и «голый» объект параметров.
 * Берутся только известные параметры нужного типа поверх умолчаний; всё остальное попадает в ignored.
 * Набор tradfi_smart (presets/*.json) тоже принимается: он превращается в параметры режима TradFi (preset — имя набора и замечания по разбору).
 */
export function parseConfig(text: string, envDefaults: Params): { params: Params; tf: TfMode | null; ignored: string[]; preset?: { name: string | null; notes: string[] } } {
  const defaults: Params = { ...envDefaults, date_from: envDefaults.date_from ?? null, date_to: envDefaults.date_to ?? null };      // период в env-умолчаниях не задаётся, но в конфиге бывает
  let raw: unknown;
  try {
    raw = JSON.parse(text);
  } catch {
    throw new Error('Не удалось разобрать JSON — вставьте конфиг целиком, как его скачали кнопкой «Скачать конфиг».');
  }
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new Error('Ожидается JSON-объект с параметрами.');
  const obj = raw as Record<string, unknown>;
  if (isTradfiPreset(obj)) {
    const r = presetToParams(obj, defaults);
    return { params: r.params, tf: null, ignored: [], preset: { name: r.name, notes: r.notes } };
  }
  if (obj.format !== undefined && obj.format !== CONFIG_FORMAT) throw new Error(`Это не конфиг Maverick (format = «${String(obj.format)}»).`);
  const src = (obj.params && typeof obj.params === 'object' ? obj.params : obj) as Record<string, unknown>;
  const out: Record<string, unknown> = { ...defaults };
  const ignored: string[] = [];
  for (const [k, v] of Object.entries(src)) {
    if (k === 'tradfi') {                                  // настройки режима TradFi: проверяются и достраиваются умолчаниями
      if (v && typeof v === 'object') out.tradfi = normalizeTradfi(v);
      continue;
    }
    if (!(k in defaults)) {
      if (obj.params || k !== 'format') ignored.push(k);
      continue;
    }
    const d = (defaults as unknown as Record<string, unknown>)[k];
    const ok = kind(v) === kind(d) || (v === null && NULLABLE.has(k)) || (d === null && (typeof v === 'number' || typeof v === 'string'));
    if (ok) out[k] = v;
    else ignored.push(k);
  }
  for (const [k, v] of Object.entries(LEGACY_OFF)) if (!(k in src)) out[k] = v;
  for (const k of ['weekend_no_entry', 'weekend_close']) if (!(k in src) && 'weekdays_only' in src) out[k] = !!out.weekdays_only;       // конфиг со старой общей галочкой «только будни»: обе опции сразу
  if (out.entry_mode === 'tradfi' && !out.tradfi) out.tradfi = normalizeTradfi(null);
  if (out.entry_mode !== 'tradfi') delete out.tradfi;
  const tf = obj.tf === 'auto' || typeof obj.tf === 'number' ? (obj.tf as TfMode) : null;
  return { params: out as unknown as Params, tf, ignored };
}
