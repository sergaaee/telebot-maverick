"""TradFi: условия правила «по уровню / при пересечении порога вверх / вниз» (движок Scanner и бэктест)."""
import pytest

from app.tradfi import engine as E
from app.tradfi.store import Snapshot
from tradfi_scenarios import DEPTHS, MAX_LEVERAGE, TREND_META

from test_tradfi_api import S0, SNAP, make_client, make_db, post  # noqa: F401


def snap(time, ratios, ok=None, trend=None):
    s = Snapshot(time, ratios, ok or [True] * len(ratios))
    s.trend = trend if trend is not None else [0] * 25
    return s


def scanner(signals, trade=None, trend=None, incomplete=False):
    saved = {"signals": signals, "trade": trade or {}, "incomplete": incomplete, **({"trend": trend} if trend else {})}
    return E.Scanner(E.normalize_strategy(saved, "average"), DEPTHS, TREND_META, E.trade_rules(MAX_LEVERAGE))


def cond(depth, op, value, cross=None):
    return {"depth": depth, "op": op, "value": value, **({"cross": cross} if cross else {})}


def up(*conditions):
    return {"color": "up", "on": True, "conditions": list(conditions)}


def down(*conditions):
    return {"color": "down", "on": True, "conditions": list(conditions)}


def entries(sc, plan, step=1800, peek=False):
    """По снимкам — на каких номерах стрелка даёт вход. plan — значения отношений по глубинам [1.5, 3, 5, 8]."""
    got = []
    for k, r in enumerate(plan):
        s = snap((k + 1) * step, r)
        if peek:
            before = [dict(rule.cs) for rule in sc.active]
            found = sc.peek(s)
            assert [dict(rule.cs) for rule in sc.active] == before                      # peek серию не двигает
            peeked = any(f["entry"] for f in found)
        res = sc.next(s)
        now = any(a["entry"] for a in res["arrows"].values())
        if peek:
            assert peeked == now, k
        got.append(int(now))
    return [k for k, v in enumerate(got) if v]


def at3(*values):
    return [[1, v, 1, 1] for v in values]


S = at3(1.0, 2.5, 2.6, 1.5, 2.2, 2.3)                                       # глубина 3 %: порог > 2


def test_level_is_the_default_and_the_old_behaviour():
    assert entries(scanner([up(cond("3", ">", "2"))]), S) == [1, 2, 4, 5]
    assert entries(scanner([up(cond("3", ">", "2", "level"))]), S) == [1, 2, 4, 5]
    assert not scanner([up(cond("3", ">", "2"))]).cross and scanner([up(cond("3", ">", "2", "up"))]).cross


def test_up_enters_the_zone_once_per_series_and_down_leaves_it():
    assert entries(scanner([up(cond("3", ">", "2", "up"))]), S) == [1, 4]               # «>»: вверх — значение стало выше порога
    assert entries(scanner([up(cond("3", ">", "2", "down"))]), S) == [3]               # вниз — упало ниже порога после серии выше него
    assert entries(scanner([up(cond("3", ">", "2", "down"))]), at3(2.5, 1.0, 2.5, 1.0)) == [1, 3]
    assert entries(scanner([up(cond("3", ">", "2", "up"))]), at3(2.5, 2.6)) == []     # первый снимок: до него ничего не было — пересечения нет


def test_for_a_lower_zone_the_direction_is_still_by_the_value():
    sc = lambda mode: scanner([down(cond("5", "<=", "0.9", mode))])
    plan = [[1, 1, v, 1] for v in (1.2, 0.8, 0.7, 1.1, 0.9, 0.6, 1.3)]
    assert entries(sc(None), plan) == [1, 2, 4, 5]
    assert entries(sc("down"), plan) == [1, 4]            # значение стало ниже порога — вход в зону
    assert entries(sc("up"), plan) == [3, 6]              # значение стало выше порога — выход из зоны (после серии)


@pytest.mark.parametrize("op, below, above", [(">", 2.0, 2.0001), (">=", 1.9999, 2.0)])
def test_the_boundary_follows_the_operator(op, below, above):
    assert entries(scanner([up(cond("3", op, "2", "up"))]), at3(below, above)) == [1]


def test_streak_is_the_series_after_the_cross_for_up_and_before_it_for_down():
    for n, want_up, want_down in ((2, [2, 5], [3]), (3, [], []), (1, [1, 4], [3])):
        trade = {"streakUp": str(n)}
        assert entries(scanner([up(cond("3", ">", "2", "up"))], trade), S) == want_up, n
        assert entries(scanner([up(cond("3", ">", "2", "down"))], trade), S) == want_down, n
    assert entries(scanner([up(cond("3", ">", "2", "down"))], {"streakUp": "2"}), at3(2.5, 1.5, 2.5, 2.5, 1.5)) == [4]       # серия из одного снимка не в счёт


def test_streak_mode_does_not_matter_for_a_crossing_rule():
    for mode in ("each", "once"):
        assert entries(scanner([up(cond("3", ">", "2", "up"))], {"streakMode": mode}), S) == [1, 4]


def test_other_conditions_of_the_rule_must_hold_at_the_cross():
    rule = up(cond("3", ">", "2", "up"), cond("5", ">", "1.8"))
    plan = [[1, 1.0, 2.0, 1], [1, 2.5, 1.0, 1], [1, 2.6, 2.0, 1], [1, 1.5, 2.0, 1], [1, 2.5, 2.0, 1]]
    assert entries(scanner([rule]), plan) == [4]                      # на 1-м снимке порог пересечён, но «5 %» не выполнено; на 2-м условия выполнены, а пересечения уже нет
    leave = up(cond("3", ">", "2", "down"), cond("5", ">", "1.8"))
    assert entries(scanner([leave]), [[1, 2.5, 2.0, 1], [1, 1.5, 1.0, 1]]) == []
    assert entries(scanner([leave]), [[1, 2.5, 2.0, 1], [1, 1.5, 2.0, 1]]) == [1]


def test_several_crossing_conditions_must_cross_together_and_kinds_cannot_be_mixed():
    both = up(cond("3", ">", "2", "up"), cond("5", ">", "1.8", "up"))
    assert entries(scanner([both]), [[1, 1, 1, 1], [1, 2.5, 1.0, 1], [1, 2.5, 2.0, 1], [1, 1, 1, 1], [1, 2.5, 2.0, 1]]) == [4]      # пересекли разом только на 5-м снимке
    mixed = up(cond("3", ">", "2", "up"), cond("5", ">", "1.8", "down"))
    sc = scanner([mixed, up(cond("3", ">", "2"))])
    assert "одного вида" in sc.signals[0].state and sc.signals[1].state is None and [r.number for r in sc.active] == [2]
    assert scanner([up(cond("3", ">", "2", "sideways"))]).signals[0].state == "ошибка в моменте срабатывания условия"


def test_gaps_unknown_values_and_incomplete_books_give_no_cross():
    sc = scanner([up(cond("3", ">", "2", "up"))])
    assert [int(sc.next(snap(t, r))["arrows"].get("up", {}).get("entry", False)) for t, r in zip((1800, 3600, 7200, 9000), at3(1.0, 1.0, 2.5, 2.5))] == [0, 0, 0, 0]   # снимка 5400 нет: прошлый не соседний
    sc = scanner([up(cond("3", ">", "2", "up"))])
    r = sc.next(snap(1800, [1, None, 1, 1]))
    assert r["unknown"] is True
    assert sc.next(snap(3600, [1, 2.5, 1, 1]))["arrows"] == {}                            # прошлое значение неизвестно — пересечения нет
    sc = scanner([up(cond("3", ">", "2", "down"))])                                       # выход из зоны: пропавшее значение — не «упало ниже порога»
    sc.next(snap(1800, [1, 2.5, 1, 1]))
    r = sc.next(snap(3600, [1, None, 1, 1]))
    assert r["hits"] == [] and r["arrows"] == {} and r["unknown"] is True
    assert sc.next(snap(5400, [1, 1.0, 1, 1]))["arrows"] == {}                               # а на следующем снимке прошлое значение неизвестно — пересечения нет
    sc = scanner([up(cond("3", ">", "2", "up"))])
    sc.next(snap(1800, [1, 1.0, 1, 1]))
    r = sc.next(snap(3600, [1, 2.5, 1, 1], ok=[True, False, True, True]))               # данные ненадёжны: решить нельзя
    assert r["hits"] == [] and r["unknown"] is True
    sc = scanner([up(cond("3", ">", "2", "up"))], incomplete=True)
    sc.next(snap(1800, [1, 1.0, 1, 1], ok=[True, False, True, True]))
    assert sc.next(snap(3600, [1, 2.5, 1, 1], ok=[True, False, True, True]))["arrows"]["up"]["entry"] is True


def test_trend_filter_blocks_the_crossing_entry_and_it_is_not_repeated():
    trend = {"long": {"direction": "above", "periods": [10], "frames": ["1h"]}}
    sc = scanner([up(cond("3", ">", "2", "up"))], trend=trend)
    r = sc.next(snap(1800, [1, 1.0, 1, 1], trend=[-1] + [0] * 24))
    r = sc.next(snap(3600, [1, 2.5, 1, 1], trend=[-1] + [0] * 24))                       # цена ниже EMA: стрелка отфильтрована
    assert r["arrows"]["up"]["entry"] is False and r["arrows"]["up"]["trend"] is not None
    r = sc.next(snap(5400, [1, 2.6, 1, 1], trend=[1] + [0] * 24))
    assert not r["arrows"].get("up", {}).get("entry")                                    # пересечение было на прошлом снимке — вход не «догоняет»


def test_a_level_rule_and_a_crossing_rule_of_one_color_together():
    sc = scanner([up(cond("3", ">", "2", "up")), up(cond("5", ">", "1.8"))])
    plan = [[1, 1.0, 1.0, 1], [1, 2.5, 1.0, 1], [1, 2.6, 2.0, 1], [1, 2.7, 1.0, 1]]
    assert entries(sc, plan) == [1, 2]                                                   # 1: пересечение; 2: правило по уровню


def test_peek_matches_next_and_does_not_move_the_series():
    sc = scanner([up(cond("3", ">", "2", "up"))], {"streakUp": "2"})
    assert entries(sc, S, peek=True) == [2, 5]
    sc = scanner([up(cond("3", ">", "2", "down"))])
    assert entries(sc, S, peek=True) == [3]


def test_rule_text_mentions_the_crossing_and_the_old_text_is_unchanged():
    rules = scanner([up(cond("3", ">", "2", "up"), cond("5", "<", "4", "down"), cond("8", ">=", "1"))]).signals
    assert E.describe_rule(rules[0]) == "3 % > 2 (пересекает вверх) и 5 % < 4 (пересекает вниз) и 8 % ≥ 1"
    assert E.describe_rule(scanner([up(cond("3", ">", "2"))]).signals[0]) == "3 % > 2"


# ---------- бэктест через API ----------
def rows_for(values):
    ratios = {k: [1, v, 1, 1] for k, v in values.items()}
    return [{"ts": S0 + SNAP * k, "ratios": ratios.get(k, [1.0, 1.0, 1.0, 1.0])} for k in range(1, 3 * 48 + 1)]


def run(client, **cond):
    st, j = post(client, tradfi={"signals": [{"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": "2", **cond}]}], "maxLong": "", "maxShort": ""})
    assert st == 200, j
    return j


def test_backtest_follows_the_scanner(tmp_path, monkeypatch):
    make_db(tmp_path / "marketdata.db", rows=rows_for({4: 2.5, 5: 2.6, 6: 2.7, 8: 2.5, 9: 2.4}))
    c = make_client(tmp_path, monkeypatch, db=False)
    stamp = lambda j: [round((t["entry_ts"] / 1000 - S0) / SNAP) if t["entry_ts"] > 1e11 else round((t["entry_ts"] - S0) / SNAP) for t in j["trades"]]
    assert stamp(run(c)) == [4, 5, 6, 8, 9]
    assert stamp(run(c, cross="level")) == [4, 5, 6, 8, 9]
    assert stamp(run(c, cross="up")) == [4, 8]
    assert stamp(run(c, cross="down")) == [7, 10]


def test_old_settings_look_the_same_and_a_wrong_mode_is_rejected(tmp_path, monkeypatch):
    make_db(tmp_path / "marketdata.db", rows=rows_for({4: 2.5}))
    c = make_client(tmp_path, monkeypatch, db=False)
    saved = run(c, cross="level")["params"]["tradfi"]["signals"][0]["conditions"][0]
    assert "cross" not in saved                                                        # обычное условие в ответе без нового поля
    assert run(c, cross="up")["params"]["tradfi"]["signals"][0]["conditions"][0]["cross"] == "up"
    r = c.post("/api/backtest", json={"entry_mode": "tradfi", "tradfi": {"signals": [{"color": "up", "conditions": [{"depth": "3", "op": ">", "value": "2", "cross": "sideways"}]}]}})
    assert r.status_code == 422


# ---------- сигналы в Telegram и автоторговля: пока только по уровню ----------
def test_telegram_signals_and_autotrade_refuse_a_crossing_condition(tmp_path, monkeypatch):
    from test_tradfi_notify import World
    from app.tradfi import notify
    world = World(tmp_path, monkeypatch)
    crossing = [{"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": "2", "cross": "up"}]}]
    with pytest.raises(notify.Refused) as e:
        world.subscribe(tradfi={"signals": crossing})
    assert e.value.status == 422 and "только в бэктесте" in str(e.value) and "пересечении" in str(e.value)
    world.subscribe(tradfi={"signals": [{"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": "2", "cross": "level"}]}]})      # «по уровню» — как раньше
