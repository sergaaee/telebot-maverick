import { useEffect, useState } from 'react';
import { HELP } from '../helpTexts';
import type { TradfiNow } from '../types';
import Help from './Help';

const clock = (ms: number) => new Date(ms).toISOString().slice(11, 16);
/** Время снимка: только часы и минуты, а если он не сегодняшний — с датой. */
const when = (ms: number) => (Math.abs(Date.now() - ms) > 12 * 3600_000 ? `${new Date(ms).toISOString().slice(0, 10)} ${clock(ms)}` : clock(ms));
const ago = (min: number) => (min < 1 ? 'только что' : min < 90 ? `${min} мин назад` : min < 48 * 60 ? `${(min / 60).toFixed(1)} ч назад` : `${Math.round(min / 1440)} дн назад`);
const BEHIND = 180;      // сек: данные старше этого помечаются как отстающие

/** Строка «Сейчас» режима TradFi (как в шапке tradfi_smart): последний полученный минутный стакан и то, что ожидается к следующему отчёту. */
export default function TradfiNowBar({ now, depths, stale }: { now: TradfiNow; depths: string[]; stale: boolean }) {
  const [tick, setTick] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setTick(Date.now()), 15000);
    return () => clearInterval(t);
  }, []);
  const { latest, preview } = now;
  const behind = latest ? Math.round((tick - latest.at) / 60000) : 0;
  const values = (ratios: (number | null)[], ok: boolean[]) =>
    depths.map((d, i) => (
      <span className="mb-val" key={d}>
        {d} % <b className={ok[i] ? '' : 'muted'}>{ratios[i] == null ? '–' : ratios[i]!.toFixed(2)}</b>
        {!ok[i] && <span className="muted" title="Этой глубине верить нельзя: стакан пришёл обрезанным или пересечённым"> (неполные)</span>}
      </span>
    ));
  return (
    <div className="metrics-bar" data-testid="tf-now">
      <span className="mb-title">Сейчас <Help text={HELP.tradfi_now} /></span>
      {latest ? (
        <span className="mb-src" data-testid="tf-now-latest">
          <b>Стакан на {when(latest.at)}</b>
          {values(latest.ratios, latest.ok)}
          <span className={behind * 60 > BEHIND ? 'warn-text' : 'muted'}>{ago(behind)}{behind * 60 > BEHIND ? ' — данные отстают' : ''}</span>
        </span>
      ) : (
        <span className="muted">в базе нет минутного стакана этого источника</span>
      )}
      {preview && (
        <span className="mb-src" data-testid="tf-now-preview">
          <b>Предварительно к {when(preview.time)}</b>
          {preview.averaged && <span className="muted">(среднее пока по {preview.minutes} мин)</span>}
          {values(preview.ratios, preview.ok)}
          {preview.pending.length === 0 ? (
            <span className="muted">сигналов при таких значениях нет</span>
          ) : (
            preview.pending.map((p) => (
              <span key={p.color} className={p.entry ? (p.color === 'up' ? 'pos' : 'neg') : 'muted'} title={p.rules.join('; ')}>
                {p.color === 'up' ? '▲ лонг' : '▼ шорт'} — {p.text}
              </span>
            ))
          )}
        </span>
      )}
      {stale && <span className="muted" title="Появились новые данные, расчёт ещё не обновлён">(на момент последнего расчёта)</span>}
    </div>
  );
}
