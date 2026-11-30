"""Вызовы Telegram Bot API для сигналов режима TradFi. Токен не попадает ни в тексты ошибок, ни в журнал."""
import httpx


class TelegramError(Exception):
    def __init__(self, text, retry_after=0, drop=False, blocked=False):
        super().__init__(text)
        self.retry_after = retry_after      # сек: Telegram просит подождать
        self.drop = drop                    # это сообщение не примут и со второго раза
        self.blocked = blocked              # бот не может написать в этот чат (пользователь не нажал Start или заблокировал бота)


class Telegram:
    def __init__(self, token_fn, client=None, base="https://api.telegram.org"):
        self.token = token_fn               # функция: токен читается при каждом обращении
        self.base = base.rstrip("/")        # свой адрес Bot API: локальный сервер Telegram или заглушка в проверках
        self.client = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))

    def call(self, method, params=None, photo=None):
        token = self.token()
        if not token:
            raise TelegramError("нет SIGNALBOT_TOKEN в окружении backend")
        try:
            r = self.client.post(f"{self.base}/bot{token}/{method}", data=params,
                                 files={"photo": ("signal.png", photo, "image/png")} if photo else None)
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise TelegramError(f"нет связи с Telegram ({type(e).__name__})") from None      # в тексте исключения есть адрес с токеном
        if body.get("ok"):
            return body["result"]
        code, text = body.get("error_code"), str(body.get("description", "")).replace(token, "***")
        if code == 429:
            raise TelegramError("Telegram просит подождать", retry_after=body.get("parameters", {}).get("retry_after", 30))
        if code == 403 or "chat not found" in text:
            raise TelegramError("бот не может написать в этот чат: откройте бота в Telegram и нажмите Start", blocked=True)
        if code in (401, 404):
            raise TelegramError("Telegram не принял SIGNALBOT_TOKEN: проверьте его в .env")
        raise TelegramError(f"Telegram: {code} {text}", drop=code == 400)

    def send(self, chat, text, photo=None):
        params = {"chat_id": chat, "parse_mode": "HTML"}
        if photo:
            return self.call("sendPhoto", {**params, "caption": text}, photo)
        return self.call("sendMessage", {**params, "text": text, "link_preview_options": '{"is_disabled": true}'})
