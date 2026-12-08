# HyperUnit

Дашборд для циклу гаманця: Bitget → Unit → Hyperliquid → Bitget.
Цикл у `pipeline/` за ліцензією MIT, на публічних API, без builder fee.

## Локально

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
.venv/bin/python -m uvicorn hu.main:create_app --factory --host 127.0.0.1 --port 8820
```

Відкрий `http://127.0.0.1:8820`.

`HU_MASTER_KEY` створюється при першому старті і дописується в `.env`. Без нього збережені ключі не розшифрувати. Файл `.env` у git не потрапляє. Збережи його копію окремо.

Для локального запуску в `.env` має бути `HU_REQUIRE_PANEL_USER=0`. Якщо поставити `1`, кожен запит має приходити з заголовком `X-Panel-User`.

Ключі Bitget і Telegram вводь у дашборді, розділ «Параметри». Вони шифруються і назад не показуються.

## Bitget

Права ключа: Spot (читання і торгівля) і Withdraw. У вайтлист IP ключа постав публічну адресу машини, з якої йдуть запити. Кожну адресу гаманця додай у вайтлист виводу, мережа ETH (ERC-20). «Адреса повернення» — депозитна адреса ETH на Bitget.

## Тести

```bash
python -m pytest tests
```
