"""Сохранённый прогон с «В безубыток после движения цены» (только бэктест) в мониторинг не попадает: бот на бирже стоп так не переносит."""
from app.config import load_settings
from app.main import create_app
from test_auth import H_, _open_cfg, auth_env, client, login  # noqa: F401


def test_a_saved_run_with_the_option_is_left_out_of_the_monitor(auth_env):
    db = auth_env
    alice = db.check_login("alice", "alice-password")
    db.save_run(alice["id"], "обычный", _open_cfg(), "auto", {})
    db.save_run(alice["id"], "с переносом", {**_open_cfg(), "be_after_move_pct": 0.5}, "auto", {})
    c = client(create_app(load_settings()))
    assert login(c, "alice", "alice-password").status_code == 200
    titles = [e["name"] for e in c.post("/api/monitor", json={"runs": True}, headers=H_).json()["entries"]]
    assert "Прогон: обычный" in titles and "Прогон: с переносом" not in titles
