/**
 * setInterval, который не ходит на сервер, пока вкладка скрыта (другая вкладка, свёрнутое окно): фоновые вкладки не должны каждые 20–30 секунд заставлять сервер пересчитывать
 * мониторинг и данные. Когда вкладку снова открыли, пропущенное обновление выполняется сразу. keepHidden — продолжать и в скрытой вкладке (например, пока идёт загрузка,
 * о завершении которой нужно сообщить уведомлением). Возвращает функцию остановки.
 */
export function visibleInterval(fn: () => void, ms: number, keepHidden = false): () => void {
  let missed = false;
  const tick = () => {
    if (document.hidden && !keepHidden) {
      missed = true;
      return;
    }
    missed = false;
    fn();
  };
  const onVisible = () => {
    if (!document.hidden && missed) {
      missed = false;
      fn();
    }
  };
  const timer = setInterval(tick, ms);
  document.addEventListener('visibilitychange', onVisible);
  return () => {
    clearInterval(timer);
    document.removeEventListener('visibilitychange', onVisible);
  };
}
