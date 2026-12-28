import { useEffect, useRef } from 'react';
import { fmtHold, fmtPct, fmtPrice, fmtTs, fmtUsd, signClass } from '../format';
import { HELP } from '../helpTexts';
import type { Trade } from '../types';
import Help from './Help';

export default function TradesTable({ trades, selected, onSelect, top = false, onExport, platform = false }: { trades: Trade[]; selected: number | null; onSelect: (n: number) => void; top?: boolean; onExport?: () => void; platform?: boolean }) {
  const row = useRef<HTMLTableRowElement>(null);
  useEffect(() => {
    row.current?.scrollIntoView({ block: 'nearest' });
  }, [selected]);

  const tradfi = !top && trades.some((t) => t.tradfi);                 // режим TradFi: вместо метрик Deep — сработавшие правила и значения стакана
  const dual2 = !top && trades.some((t) => t.scalp2 != null || t.local2 != null || t.global2 != null);       // режим «Два источника»: рядом метрики второго источника
  if (!trades.length) return <div className="empty">{top ? 'Сделок по топ-коинам нет — проверьте параметры или скачайте свечи' : 'Сделок нет — измените параметры'}</div>;
  return (
    <div className="table-wrap">
      {onExport && (
        <div className="table-bar">
          <span className="muted">{trades.length} сделок</span>
          <button type="button" className="ghost" onClick={onExport} data-testid="export-csv">⬇ CSV</button>
          <Help text={HELP.csv_trades} />
        </div>
      )}
      <table className="trades">
        <thead>
          <tr>
            <th>#</th><th>сторона</th><th>вход (UTC)</th><th>цена</th><th>выход</th><th>цена</th><th>причина</th>
            <th>тейки</th><th>PnL</th><th>PnL $</th>{trades.some((t) => t.funding_usd != null) && <th title="Фандинг сделки в $: уплачено (−) / получено (+); уже учтён в PnL">фандинг $</th>}<th>держал</th>{top ? <><th>монета</th><th>в отчёте</th></> : tradfi ? <><th title="Сработавшие правила сигнала и значения отношения покупок к продажам на их глубинах">сигнал</th><th title="Сколько отчётов со стрелкой подряд было к входу / сколько нужно">серия</th></> : platform ? <><th>Delta Index</th><th>Scalp</th></> : <><th>Local</th><th>Scalp</th><th>Global</th>{dual2 && <><th title="Метрики второго источника на момент сигнала">Local 2</th><th title="Метрики второго источника на момент сигнала">Scalp 2</th><th title="Метрики второго источника на момент сигнала">Global 2</th></>}</>}
          </tr>
        </thead>
        <tbody>
          {trades.map((t) => (
            <tr key={t.n} ref={t.n === selected ? row : undefined} className={t.n === selected ? 'sel' : ''} onClick={() => onSelect(t.n)}>
              <td>{t.n}</td>
              <td className={t.side === 'long' ? 'pos' : 'neg'}>{t.side === 'long' ? 'лонг' : 'шорт'}</td>
              <td>{fmtTs(t.entry_ts)}</td>
              <td title={t.limit ? `${t.limit.dir === 'breakout' ? 'вход по ходу' : 'лимитка на откат'}: сигнал ${fmtPrice(t.limit.ref)} → ${fmtPrice(t.limit.level)}, исполнена через ${fmtHold(t.limit.wait_h)}` : undefined}>{fmtPrice(t.entry)}{t.limit ? ' ⏱' : ''}</td>
              <td>{fmtTs(t.exit_ts)}</td>
              <td>{fmtPrice(t.exit)}</td>
              <td><span className={`tag tag-${t.reason}`} title={t.sl_market && t.reason === 'SL' ? 'стоп-лосс по маркету: закрыто по рынку на отчёте с метриками ниже порогов, цена выхода — open свечи отчёта' : t.ambiguous ? 'В одной минуте были и стоп, и тейк (или безубыток): порядок цен неизвестен, засчитан худший исход' : undefined}>{t.reason}{t.ambiguous ? '?' : ''}</span>{t.pyramid && <span className="tag tag-add" title="Добор в открытую позицию"> +{(t.leg ?? 2) - 1}</span>}{!!t.adds_n && <span className="tag tag-add" title={`Усреднение: доборов ${t.adds_n}, средняя цена входа ${fmtPrice(t.entry)} (первый вход ${fmtPrice(t.entry_first ?? t.entry)})`}> ×{t.adds_n + 1}</span>}</td>
              <td title={t.fills.map((f) => `${f.label} ${Math.round(f.share * 100)}% @ ${fmtPrice(f.price)}`).join(' → ')}>
                {t.tps.length > 1 ? `${t.tp_hits}/${t.tps.length}` : t.tp_hits ? '1/1' : '–'}
              </td>
              <td className={signClass(t.pnl_pct)}>{fmtPct(t.pnl_pct)}</td>
              <td className={signClass(t.pnl_usd)}>{fmtUsd(t.pnl_usd)}</td>
              {trades.some((x) => x.funding_usd != null) && <td className={signClass(-(t.funding_usd ?? 0))} title={t.funding_pct != null ? `${t.funding_pct.toFixed(4)}% от объёма` : undefined}>{t.funding_usd != null ? fmtUsd(-t.funding_usd, 2) : '–'}</td>}
              <td>{fmtHold(t.hold_h)}</td>
              {top ? (
                <>
                  <td title={t.partial ? 'Окно ещё не закончилось — сделка может быть не завершена' : undefined}>{t.symbol?.split('/')[0]}{t.partial ? ' ⏳' : ''}</td>
                  <td>{t.top_value?.toFixed(2) ?? '–'}</td>
                </>
              ) : tradfi ? (
                <>
                  <td title={t.tradfi ? Object.entries(t.tradfi.ratios).map(([d, v]) => `${d} %: ${v == null ? '–' : v.toFixed(3)}`).join(' · ') : undefined}>
                    {t.tradfi ? t.tradfi.values.map((v) => `${v.depth}%: ${v.value == null ? '–' : v.value.toFixed(2)}`).join(' · ') || '–' : '–'}
                  </td>
                  <td title={t.tradfi?.rules.join('; ')}>{t.tradfi ? `${t.tradfi.streak.length ?? '–'}/${t.tradfi.streak.need ?? '–'}` : '–'}</td>
                </>
              ) : (
                <>
                  <td>{t.local?.toFixed(2) ?? '–'}</td>
                  <td>{t.scalp?.toFixed(2) ?? '–'}</td>
                  {!platform && <td>{t.global?.toFixed(2) ?? '–'}</td>}
                  {dual2 && <><td>{t.local2?.toFixed(2) ?? '–'}</td><td>{t.scalp2?.toFixed(2) ?? '–'}</td><td>{t.global2?.toFixed(2) ?? '–'}</td></>}
                </>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
