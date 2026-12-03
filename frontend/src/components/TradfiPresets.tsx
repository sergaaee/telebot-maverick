import { useCallback, useEffect, useState } from 'react';
import { deleteTradfiPreset, getTradfiPreset, getTradfiPresets, saveTradfiPreset } from '../api';
import { paramsToPreset } from '../tradfi';
import type { Params, TradfiInstrument, TradfiPresetItem, TradfiPresetList } from '../types';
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
export default function TradfiPresets({ instrument, p, onApply, onWatch, signals }: {
  instrument: TradfiInstrument;
  /** текущие настройки страницы: из них собирается сохраняемый набор */
  p: Params;
  onApply: (text: string) => string | null;
  /** настройки набора в виде параметров бэктеста — без применения к странице (для «Следить за набором»); текст ошибки приходит исключением */
  onWatch: (text: string) => { params: import('../types').Params; name: string | null };
  signals: SignalsApi;
}) {
  const [list, setList] = useState<TradfiPresetList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState('');
  const [applied, setApplied] = useState<string | null>(null);
  const [saveName, setSaveName] = useState('');
  const [saved, setSaved] = useState<string | null>(null);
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
  /** Сохраняет настройки страницы в библиотеку на сервере (presets/<инструмент>/<имя>.json); занятое своё имя — после подтверждения. */
  const save = async () => {
    const name = saveName.trim();
    if (!name) return;
    setError(null);
    setSaved(null);
    const preset = paramsToPreset(p, name);
    try {
      let r;
      try {
        r = await saveTradfiPreset(instrument.id, name, preset);
      } catch (e) {
        if (!(e instanceof Error) || !e.message.includes('уже есть в библиотеке') || !window.confirm(`Набор «${name}» уже есть в библиотеке. Заменить его текущими настройками?`)) throw e;
        r = await saveTradfiPreset(instrument.id, name, preset, true);
      }
      setList((old) => (old ? { ...old, exists: true, presets: r.presets } : old));
      setSelected(r.file);
      setSaveName('');
      setSaved(`набор «${r.file}» сохранён в ${r.dir}/${instrument.id}/`);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };
  const remove = async () => {
    if (!current?.own || !window.confirm(`Удалить набор «${current.name}» из библиотеки на сервере?`)) return;
    setError(null);
    setSaved(null);
    try {
      const r = await deleteTradfiPreset(instrument.id, current.file);
      setList((old) => (old ? { ...old, presets: r.presets } : old));
      setSelected('');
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
            {items.map((x) => (
              <option key={x.file} value={x.file} disabled={!usable(x)} title={x.description.join('\n')}>
                {x.own ? '★ ' : ''}{x.name}{x.results?.totalReturn != null ? ` · ${pct(x.results.totalReturn, 0)}` : ''}{usable(x) ? '' : ` — нет стакана «${x.source}»`}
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
            {current.own && <button type="button" className="ghost" onClick={() => void remove()} data-testid="tf-preset-delete" title="Удалить набор, сохранённый с сайта, из папки на сервере">🗑</button>}
            <button type="button" className="ghost" onClick={() => void watch()} disabled={!!signals.busy || (!!signals.data && !signals.data.enabled)} data-testid="tf-preset-watch">🔔 Следить за набором</button>
            <Help text={HELP.tradfi_signals_watch_preset} />
          </div>
        </>
      )}
      <div className="field col">
        <Label text="Сохранить текущие настройки" help="tradfi_preset_save" />
        <div className="add-asset-row">
          <input type="text" className="wide" value={saveName} maxLength={120} placeholder="имя набора" onChange={(e) => setSaveName(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && void save()} data-testid="tf-preset-name" aria-label="Имя набора для сохранения" />
          <button type="button" className="ghost" disabled={!saveName.trim()} onClick={() => void save()} data-testid="tf-preset-save">💾 В библиотеку</button>
        </div>
      </div>
      {saved && !error && <div className="src-info pos" data-testid="tf-preset-saved">{saved}</div>}
      {applied && !error && <div className="src-info">применён набор «{applied}»</div>}
      {list && !list.exists && <div className="src-info warn-text" data-testid="tf-preset-missing">папки с наборами нет: {list.dir}/{instrument.id} — скопируйте presets из tradfi_smart (см. DEPLOY.md)</div>}
      {error && <div className="src-info bad-text">{error}</div>}
    </div>
  );
}
