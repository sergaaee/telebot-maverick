import { useCallback, useEffect, useState } from 'react';
import { getTradfiPreset, getTradfiPresets } from '../api';
import type { TradfiInstrument, TradfiPresetItem, TradfiPresetList } from '../types';
import Help from './Help';
import { Label } from './fields';
import { HELP } from '../helpTexts';
import type { SignalsApi } from './TradfiSignals';

const pct = (v: number | null | undefined, d = 1) => (v == null ? '–' : `${v > 0 ? '+' : ''}${v.toFixed(d)}%`);

/** Одной строкой: что в наборе сохранено (доходность, сделки, Шарп, просадка). */
export function savedLine(r: TradfiPresetItem['results']): string {
  if (!r) return 'итог в наборе не сохранён';
  return [`доходность ${pct(r.totalReturn)}`, `сделок ${r.trades ?? '–'}`, r.winRate != null ? `winrate ${r.winRate.toFixed(0)}%` : '', r.sharpe != null ? `Шарп ${r.sharpe.toFixed(2)}` : '',
    r.maxDrawdown != null ? `просадка ${pct(r.maxDrawdown)}` : ''].filter(Boolean).join(' · ');
}

/** Наборы tradfi_smart с сервера: список для текущего инструмента и применение выбранного одним нажатием. */
export default function TradfiPresets({ instrument, onApply, onWatch, signals }: {
  instrument: TradfiInstrument; onApply: (text: string) => string | null;
  /** настройки набора в виде параметров бэктеста — без применения к странице (для «Следить за набором»); текст ошибки приходит исключением */
  onWatch: (text: string) => { params: import('../types').Params; name: string | null };
  signals: SignalsApi;
}) {
  const [list, setList] = useState<TradfiPresetList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState('');
  const [applied, setApplied] = useState<string | null>(null);
  const load = useCallback(() => {
    setError(null);
    getTradfiPresets(instrument.id).then(setList).catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }, [instrument.id]);
  useEffect(() => {
    setList(null);
    setSelected('');
    setApplied(null);
    load();
  }, [load]);
  const items = list?.presets ?? [];
  const current = items.find((p) => p.file === selected);
  const usable = (p: TradfiPresetItem) => !p.source || instrument.sources.includes(p.source);
  const apply = async () => {
    if (!current) return;
    setError(null);
    try {
      const err = onApply(JSON.stringify(await getTradfiPreset(instrument.id, current.file)));
      if (err) setError(err);
      else setApplied(current.name);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };
  const watch = async () => {
    if (!current) return;
    setError(null);
    try {
      const { params, name } = onWatch(JSON.stringify(await getTradfiPreset(instrument.id, current.file)));
      await signals.watch(name || current.name, params);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };
  return (
    <div data-testid="tf-presets" className="tf-presets">
      <div className="field col">
        <Label text="Набор" />
        <div className="add-asset-row">
          <select className="wide" value={selected} onChange={(e) => setSelected(e.target.value)} data-testid="tf-preset-select" disabled={!items.length}>
            <option value="">{list ? (items.length ? `выберите набор (${items.length})` : 'наборов нет') : 'загрузка…'}</option>
            {items.map((p) => (
              <option key={p.file} value={p.file} disabled={!usable(p)} title={p.description.join('\n')}>
                {p.name}{p.results?.totalReturn != null ? ` · ${pct(p.results.totalReturn, 0)}` : ''}{usable(p) ? '' : ` — нет стакана «${p.source}»`}
              </option>
            ))}
          </select>
          <button type="button" className="ghost" onClick={load} title="Перечитать папку с наборами на сервере" aria-label="Обновить список наборов">↻</button>
        </div>
      </div>
      {current && (
        <>
          <div className="src-info" data-testid="tf-preset-info">сохранено в наборе: {savedLine(current.results)}{current.saved_at ? ` · ${current.saved_at.slice(0, 10)}` : ''}</div>
          <div className="add-asset-row">
            <button type="button" className="ghost" onClick={() => void apply()} data-testid="tf-preset-apply">Применить набор</button>
            <button type="button" className="ghost" onClick={() => void watch()} disabled={!!signals.busy || (!!signals.data && !signals.data.enabled)} data-testid="tf-preset-watch">🔔 Следить за набором</button>
            <Help text={HELP.tradfi_signals_watch_preset} />
          </div>
        </>
      )}
      {applied && !error && <div className="src-info">применён набор «{applied}»</div>}
      {list && !list.exists && <div className="src-info warn-text" data-testid="tf-preset-missing">папки с наборами нет: {list.dir}/{instrument.id} — скопируйте presets из tradfi_smart (см. DEPLOY.md)</div>}
      {error && <div className="src-info bad-text">{error}</div>}
    </div>
  );
}
