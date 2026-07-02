# ============================================================================
# Конфигурация кошельков
# ============================================================================

WALLET_EMOJI = "🔥"
WALLETS = [
    {"address": "0x28011aA95871a3daA16CF8Ba440069aB6fD0F6B8", "name": "ЦАРЬ"},
]

TELEGRAM_BOT_TOKEN = "8419690199:AAG2da6Q3Md-HHvcTLALuyB8Nvpne80GVFo"
TELEGRAM_CHAT_ID = ["981150527", ]
TIMEZONE_OFFSET = 7
DEBUG_MODE = False
IGNORED_COINS = ['BTC', 'ETH', ]

COOLDOWN_DURATION = 2
MIN_TRADE_VALUE = 10

# ============================================================================
# КОД БОТА
# ============================================================================

import asyncio
import websockets
import json
import requests
from datetime import datetime, timezone
import traceback
import ssl
import certifi


def log(msg):
    now = datetime.now().strftime("%H:%M:%S")
    print(f"[{now}] {msg}")


class HyperliquidWalletTracker:
    def __init__(self, wallet_config):
        self.wallet_address = wallet_config["address"].lower()
        self.wallet_name = wallet_config["name"]
        self.wallet_emoji = WALLET_EMOJI
        self.ws_url = "wss://api.hyperliquid.xyz/ws"
        self.api_base = "https://api.hyperliquid.xyz/info"
        self.processed_fills = set()
        self.processed_orders = set()  # Для дедупликации ордеров по oid
        self.ws = None
        self.message_count = 0
        self.coin_cooldowns = {}
        self.confirmed_subscriptions = 0

        self.stats = {
            'total_fills': 0,
            'total_orders': 0,
            'ignored_by_filter': 0,
            'ignored_by_cooldown': 0,
            'ignored_by_min_value': 0,
            'sent_notifications': 0,
            'last_activity': None
        }

    def log(self, msg):
        now = datetime.now().strftime("%H:%M:%S")
        print(f"[{now}] {msg}")

    def is_coin_on_cooldown(self, coin):
        current_time = datetime.now(timezone.utc).timestamp()
        coin_upper = coin.upper()
        if coin_upper in self.coin_cooldowns:
            if current_time - self.coin_cooldowns[coin_upper] < COOLDOWN_DURATION:
                return True
        return False

    def set_coin_cooldown(self, coin):
        current_time = datetime.now(timezone.utc).timestamp()
        self.coin_cooldowns[coin.upper()] = current_time

    def cleanup_old_cooldowns(self):
        current_time = datetime.now(timezone.utc).timestamp()
        coins_to_remove = [c for c, ts in self.coin_cooldowns.items()
                           if current_time - ts > COOLDOWN_DURATION * 2]
        for c in coins_to_remove:
            del self.coin_cooldowns[c]

    def should_ignore_coin(self, coin):
        return coin.upper() in IGNORED_COINS

    def send_to_telegram(self, message):
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
            chat_ids = TELEGRAM_CHAT_ID if isinstance(TELEGRAM_CHAT_ID, list) else [TELEGRAM_CHAT_ID]
            success_count = 0
            for chat_id in chat_ids:
                data = {'chat_id': chat_id, 'text': message, 'disable_web_page_preview': True}
                response = requests.post(url, data=data, timeout=10)
                if response.status_code == 200:
                    success_count += 1
                else:
                    self.log(f"❌ Ошибка отправки (ID: {chat_id}): {response.text}")
            if success_count > 0:
                self.log(f"✅ [{self.wallet_name[:20]}] Уведомление отправлено {success_count}/{len(chat_ids)}")
                return True
            return False
        except Exception as e:
            self.log(f"❌ Ошибка Telegram: {e}")
            return False

    def send_notification(self, message, coin=None):
        if coin:
            self.set_coin_cooldown(coin)
        print("\n" + "=" * 80)
        print(message)
        print("=" * 80 + "\n")
        self.send_to_telegram(message)

    def get_user_fills_http(self):
        try:
            payload = {"type": "userFills", "user": self.wallet_address}
            response = requests.post(self.api_base, json=payload, timeout=10)
            return response.json() if response.status_code == 200 else []
        except Exception as e:
            self.log(f"❌ Ошибка при получении fills [{self.wallet_name[:20]}]: {e}")
            return []

    def get_frontend_open_orders_http(self):
        try:
            payload = {"type": "frontendOpenOrders", "user": self.wallet_address}
            response = requests.post(self.api_base, json=payload, timeout=10)
            return response.json() if response.status_code == 200 else []
        except Exception as e:
            self.log(f"❌ Ошибка при получении open orders [{self.wallet_name[:20]}]: {e}")
            return []

    def parse_fill(self, fill):
        try:
            direction = fill.get('dir', '')
            coin = fill.get('coin', 'UNKNOWN')
            size = float(fill.get('sz', 0))
            price = float(fill.get('px', 0))
            tx_hash = fill.get('hash', '')

            if direction in ['Open Long', 'Close Short']:
                emoji, trade_direction = '🟢', 'BUY'
            elif direction in ['Close Long', 'Open Short']:
                emoji, trade_direction = '🔴', 'SELL'
            else:
                emoji, trade_direction = '⚪', 'UNKNOWN'

            position_type = 'Long' if 'Long' in direction else ('Short' if 'Short' in direction else 'Unknown')
            action = 'OPEN' if 'Open' in direction else ('CLOSE' if 'Close' in direction else 'UNKNOWN')

            return {
                'emoji': emoji,
                'position_type': position_type,
                'action': action,
                'trade_direction': trade_direction,
                'coin': coin,
                'size': size,
                'price': price,
                'hash': tx_hash,
                'value': size * price,
                'raw_direction': direction
            }
        except Exception as e:
            self.log(f"❌ Ошибка парсинга fill: {e}")
            return None

    def parse_order(self, order_info, reduce_only=False):
        """Парсинг лимитного ордера из WsBasicOrder"""
        try:
            coin = order_info.get('coin', 'UNKNOWN')
            side = order_info.get('side', '')  # B или A
            limit_px = float(order_info.get('limitPx', 0))
            sz = float(order_info.get('sz', 0))
            oid = order_info.get('oid', 0)

            if side == 'B' and not reduce_only:
                position_type = 'LONG'
                action = 'OPEN'
            elif side == 'A' and not reduce_only:
                position_type = 'SHORT'
                action = 'OPEN'
            elif side == 'A' and reduce_only:
                position_type = 'LONG'
                action = 'CLOSE'
            elif side == 'B' and reduce_only:
                position_type = 'SHORT'
                action = 'CLOSE'
            else:
                position_type = 'UNKNOWN'
                action = 'UNKNOWN'

            return {
                'emoji': '🟡',
                'position_type': position_type,
                'action': action,
                'coin': coin,
                'size': sz,
                'price': limit_px,
                'oid': oid,
                'value': sz * limit_px,
                'side': side,
                'reduce_only': reduce_only
            }
        except Exception as e:
            self.log(f"❌ Ошибка парсинга order: {e}")
            return None

    def format_fill_notification(self, fill_data):
        coin = fill_data['coin']
        coin_upper = coin.upper()
        action = fill_data['action']  # OPEN or CLOSE
        position_type = fill_data['position_type'].upper()  # LONG or SHORT

        price_str = f"${fill_data['price']:.4f}"
        size_str = f"${fill_data['value']:.2f}"

        # Тело сообщения с единым форматом
        body = f"{fill_data['emoji']} #{coin_upper} {action} {position_type}\n\n📍 Price: {price_str}\n\nSize: {size_str}"

        # Футер с биржами и сканером
        footer = (
            f"\n\nHyperliquid\n"
            f"https://app.hyperliquid.xyz/trade/{coin_upper}\n"
            f"https://app.hyperliquid.xyz/trade/{coin_upper}\n\n"
            f"MEXC\n"
            f"https://www.mexc.com/ru-RU/futures/{coin_upper}_USDT\n"
            f"https://www.mexc.com/ru-RU/futures/{coin_upper}_USDT\n\n\n"
            f"Lighter\n"
            f"https://app.lighter.xyz/trade/{coin_upper}\n"
            f"https://app.lighter.xyz/trade/{coin_upper}\n\n\n\n"
            f"HYPURRSCAN\n"
            f"https://hypurrscan.io/address/{self.wallet_address}"
        )

        header = f"{self.wallet_emoji} {self.wallet_name} {self.wallet_emoji}\n\n"
        return header + body + footer

    def format_order_notification(self, order_data):
        """Форматирование уведомления для лимитного ордера"""
        coin = order_data['coin']
        coin_upper = coin.upper()
        action = order_data['action']  # OPEN or CLOSE
        position_type = order_data['position_type'].upper()  # LONG or SHORT

        price_str = f"${order_data['price']:.4f}"
        size_str = f"${order_data['value']:.2f}"

        # Тело сообщения
        body = f"🟡 #{coin_upper} LIMIT {action} {position_type}\n\n📍 Limit Price: {price_str}\n\nSize: {size_str}"

        # Футер с биржами и сканером
        footer = (
            f"\n\nHyperliquid\n"
            f"https://app.hyperliquid.xyz/trade/{coin_upper}\n"
            f"https://app.hyperliquid.xyz/trade/{coin_upper}\n\n"
            f"MEXC\n"
            f"https://www.mexc.com/ru-RU/futures/{coin_upper}_USDT\n"
            f"https://www.mexc.com/ru-RU/futures/{coin_upper}_USDT\n\n\n"
            f"Lighter\n"
            f"https://app.lighter.xyz/trade/{coin_upper}\n"
            f"https://app.lighter.xyz/trade/{coin_upper}\n\n\n\n"
            f"HYPURRSCAN\n"
            f"https://hypurrscan.io/address/{self.wallet_address}"
        )

        header = f"{self.wallet_emoji} {self.wallet_name} {self.wallet_emoji}\n\n"
        return header + body + footer

    async def initialize(self):
        initial_fills = self.get_user_fills_http()
        for fill in initial_fills:
            fill_hash = fill.get('hash')
            if fill_hash:
                self.processed_fills.add(fill_hash)
        self.log(f"✅ [{self.wallet_name[:30]}] Загружено {len(initial_fills)} fills")

        initial_orders = self.get_frontend_open_orders_http()
        for order in initial_orders:
            oid = order.get('oid', 0)
            if oid:
                self.processed_orders.add(oid)
        self.log(f"✅ [{self.wallet_name[:30]}] Загружено {len(initial_orders)} open orders")

    async def handle_message(self, message):
        try:
            self.message_count += 1
            data = json.loads(message)
            channel = data.get('channel')

            if channel == 'subscriptionResponse':
                self.confirmed_subscriptions += 1
                if self.confirmed_subscriptions == 4:  # Обновлено на 4 подписки
                    self.log(f"✅ [{self.wallet_name[:30]}] Все подписки активны")

            elif channel == 'user':
                fills = data.get('data', {}).get('fills', [])
                if fills:
                    new_fills = [f for f in fills if f.get('hash') not in self.processed_fills]
                    if new_fills:
                        self.log(f"🔔 [{self.wallet_name[:20]}] Новых fills: {len(new_fills)}")

                for fill in fills:
                    fill_hash = fill.get('hash')
                    coin = fill.get('coin', '')

                    if self.should_ignore_coin(coin):
                        self.stats['ignored_by_filter'] += 1
                        if fill_hash:
                            self.processed_fills.add(fill_hash)
                        continue

                    if self.is_coin_on_cooldown(coin):
                        self.stats['ignored_by_cooldown'] += 1
                        if fill_hash:
                            self.processed_fills.add(fill_hash)
                        continue

                    if fill_hash and fill_hash not in self.processed_fills:
                        fill_data = self.parse_fill(fill)
                        if fill_data:
                            if fill_data['value'] < MIN_TRADE_VALUE:
                                self.stats['ignored_by_min_value'] += 1
                                self.processed_fills.add(fill_hash)
                                continue

                            msg = self.format_fill_notification(fill_data)
                            self.send_notification(msg, coin=coin)
                            self.processed_fills.add(fill_hash)
                            self.stats['total_fills'] += 1
                            self.stats['sent_notifications'] += 1
                            self.stats['last_activity'] = datetime.now(timezone.utc).timestamp()

            elif channel == 'orderUpdates':
                # WsOrder[]: каждый элемент имеет { order: WsBasicOrder, status, statusTimestamp }
                order_updates = data.get('data', [])
                if not isinstance(order_updates, list):
                    order_updates = [order_updates] if order_updates else []

                for order_update in order_updates:
                    status = order_update.get('status', '')
                    order_info = order_update.get('order', {})

                    # Все ордера со статусом 'open' — это лимитные (рыночные исполняются сразу)
                    if status != 'open':
                        continue

                    oid = order_info.get('oid', 0)
                    coin = order_info.get('coin', '')

                    if oid in self.processed_orders:
                        continue

                    if self.should_ignore_coin(coin):
                        self.stats['ignored_by_filter'] += 1
                        self.processed_orders.add(oid)
                        continue

                    if self.is_coin_on_cooldown(coin):
                        self.stats['ignored_by_cooldown'] += 1
                        self.processed_orders.add(oid)
                        continue

                    # Получаем reduceOnly через frontendOpenOrders HTTP API
                    reduce_only = False
                    try:
                        frontend_orders = self.get_frontend_open_orders_http()
                        for fo in frontend_orders:
                            if fo.get('oid') == oid:
                                reduce_only = fo.get('reduceOnly', False)
                                break
                    except Exception:
                        pass

                    order_data = self.parse_order(order_info, reduce_only)
                    if order_data:
                        if order_data['value'] < MIN_TRADE_VALUE:
                            self.stats['ignored_by_min_value'] += 1
                            self.processed_orders.add(oid)
                            continue

                        self.log(f"📋 [{self.wallet_name[:20]}] Новый лимитный ордер: {order_data['coin']} "
                                 f"{order_data['action']} {order_data['position_type']}")

                        msg = self.format_order_notification(order_data)
                        self.send_notification(msg, coin=coin)
                        self.processed_orders.add(oid)
                        self.stats['total_orders'] += 1
                        self.stats['sent_notifications'] += 1
                        self.stats['last_activity'] = datetime.now(timezone.utc).timestamp()

        except json.JSONDecodeError as e:
            self.log(f"❌ JSON Error [{self.wallet_name[:20]}]: {e}")
        except Exception as e:
            self.log(f"❌ Ошибка обработки [{self.wallet_name[:20]}]: {e}")
            if DEBUG_MODE:
                traceback.print_exc()

    async def subscribe_to_user_events(self):
        subscriptions = [
            {"method": "subscribe", "subscription": {"type": "userEvents", "user": self.wallet_address}},
            {"method": "subscribe", "subscription": {"type": "notification", "user": self.wallet_address}},
            {"method": "subscribe", "subscription": {"type": "webData2", "user": self.wallet_address}},
            {"method": "subscribe", "subscription": {"type": "orderUpdates", "user": self.wallet_address}}
            # Новая подписка
        ]
        for sub in subscriptions:
            await self.ws.send(json.dumps(sub))

    async def run(self):
        await self.initialize()

        ssl_context = ssl.create_default_context(cafile=certifi.where())
        reconnect_count = 0

        while True:
            try:
                async with websockets.connect(
                        self.ws_url,
                        ssl=ssl_context,
                        ping_interval=20,
                        ping_timeout=10,
                        open_timeout=30,
                        close_timeout=10
                ) as websocket:
                    self.ws = websocket
                    if reconnect_count > 0:
                        self.log(f"🔄 [{self.wallet_name[:20]}] Переподключение #{reconnect_count}")
                    reconnect_count += 1
                    await self.subscribe_to_user_events()
                    async for message in websocket:
                        await self.handle_message(message)
            except websockets.exceptions.ConnectionClosed:
                self.log(f"⚠️ [{self.wallet_name[:20]}] WebSocket отключен → переподключение через 5с")
                await asyncio.sleep(5)
            except asyncio.TimeoutError:
                self.log(f"⏱ [{self.wallet_name[:20]}] Таймаут → переподключение через 10с")
                await asyncio.sleep(10)
            except Exception as e:
                self.log(f"❌ [{self.wallet_name[:20]}] Ошибка: {e}")
                if DEBUG_MODE:
                    traceback.print_exc()
                await asyncio.sleep(5)


async def cleanup_task(trackers):
    """Периодическая очистка кулдаунов и статистика"""
    while True:
        await asyncio.sleep(60)
        for tracker in trackers:
            tracker.cleanup_old_cooldowns()
            if len(tracker.processed_fills) > 1000:
                tracker.processed_fills = set(list(tracker.processed_fills)[-1000:])
            if len(tracker.processed_orders) > 1000:
                tracker.processed_orders = set(list(tracker.processed_orders)[-1000:])

        if int(datetime.now().timestamp()) % 300 < 60:
            for tracker in trackers:
                if tracker.stats['total_fills'] > 0 or tracker.stats['total_orders'] > 0:
                    tracker.log(f"📊 [{tracker.wallet_name[:20]}] Fills: {tracker.stats['total_fills']} | "
                                f"Orders: {tracker.stats['total_orders']} | "
                                f"Отправлено: {tracker.stats['sent_notifications']} | "
                                f"Фильтр: {tracker.stats['ignored_by_filter']} | "
                                f"Кулдаун: {tracker.stats['ignored_by_cooldown']}")


async def main():
    log("=" * 60)
    log("🚀 HYPERLIQUID MULTI-WALLET TRACKER")
    log("=" * 60)
    log(f"👛 Кошельков: {len(WALLETS)}")
    for w in WALLETS:
        log(f"  {WALLET_EMOJI} {w['name']} — {w['address']}")
    log(f"⏱ Кулдаун: {COOLDOWN_DURATION} сек")
    log(f"💰 Мин. сумма: ${MIN_TRADE_VALUE}")
    log(f"🚫 Игнорируемые: {', '.join(IGNORED_COINS)}")
    log(f"👥 Получателей: {len(TELEGRAM_CHAT_ID)}")
    log("=" * 60)

    trackers = [HyperliquidWalletTracker(w) for w in WALLETS]

    await asyncio.gather(
        *[tracker.run() for tracker in trackers],
        cleanup_task(trackers)
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("\n[STOP] Мониторинг остановлен пользователем")