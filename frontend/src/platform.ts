import type { CrossMetric, Params, PlatformInfo } from './types';

/** Параметры для режима PLATFORM. В загруженных данных нет Global и есть только свои биржи и таймфреймы — несовместимое заменяется; пороги и всё остальное не трогаются.
 *  Ликвидаций в файле тоже нет: если их фильтр включён, они берутся из того же источника Maverick, что и до переключения (видно в «Ликвидации из»). */
export function toPlatform(p: Params, info: PlatformInfo | undefined): Params {
  const sets = info?.datasets ?? [];
  const first = sets.find((d) => d.exchange === p.source) ?? sets[0];
  const keep = !first || sets.some((d) => d.exchange === p.platform_exchange && d.tf === p.platform_tf);
  const metric = (m: CrossMetric): CrossMetric => (m === 'global' ? 'scalp' : m);
  return {
    ...p,
    entry_mode: 'platform',
    platform_exchange: keep ? p.platform_exchange : first.exchange,
    platform_tf: keep ? p.platform_tf : first.tf,
    only: p.only === 'global' ? null : p.only,
    liq_source: p.liq_source ?? (p.liq_hours != null ? p.source : null),
    long_cross_metric: metric(p.long_cross_metric),
    short_cross_metric: metric(p.short_cross_metric),
    cool_metric: metric(p.cool_metric),
  };
}
