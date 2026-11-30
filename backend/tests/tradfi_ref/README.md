Эталон для сверки движка режима TradFi (`app/tradfi/engine.py`, `week.py`).

`strategy.js`, `backtest.js`, `weekend.js` — дословные копии из tradfi_smart (`dashboard/static/`). Их не правят: если правила в tradfi_smart
изменятся, обновите копии и проверьте `tests/test_tradfi_engine.py`. `run.mjs` — раннер: берёт данные и набор настроек (JSON в stdin),
считает так же, как дашборд (`app.js`: сканер → входы → строки лонг/шорт/всего), и печатает результат (JSON в stdout).
Без Node тесты сверки пропускаются.
