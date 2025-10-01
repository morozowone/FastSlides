import asyncio
import json
import random
import sqlite3
import aiohttp
import re
from datetime import datetime
from aiogram import Bot, Dispatcher, F, types
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import CommandStart, Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from yookassa import Configuration, Payment
from config import TOKEN, N8N_WEBHOOK_URL, PRESENTATION_PRICE, ADMIN_IDS, DATABASE_NAME
from config import YOOKASSA_TEST_MODE, YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY, YOOKASSA_RETURN_URL, PAYMENT_TIMEOUT


class UserStates(StatesGroup):
    waiting_for_template = State()
    confirm_template = State()
    waiting_for_topic = State()
    confirm_topic = State()
    waiting_for_broadcast = State()
    waiting_for_payment = State()


Configuration.account_id = YOOKASSA_SHOP_ID
Configuration.secret_key = YOOKASSA_SECRET_KEY

bot = Bot(token=TOKEN)
dp = Dispatcher()


async def set_temporary_flag(state: FSMContext, key: str, duration: int = 30):
    try:
        await state.update_data(**{key: True})
        await asyncio.sleep(duration)
        data = await state.get_data()
        if data.get(key):
            await state.update_data(**{key: False})
    except Exception:
        try:
            await state.update_data(**{key: False})
        except Exception:
            pass


# ===================== БАЗА ДАННЫХ =====================
def init_db():
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            orders_count INTEGER DEFAULT 0,
            balance INTEGER DEFAULT 0,
            referral_code TEXT,
            referrer_id INTEGER DEFAULT NULL,
            template_name TEXT DEFAULT 'DEFAULT'
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS payments (
            payment_id TEXT PRIMARY KEY,
            user_id INTEGER,
            amount INTEGER,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            yookassa_id TEXT,
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS referrals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_id INTEGER NOT NULL,
            referred_id INTEGER NOT NULL UNIQUE,
            bonus_credited BOOLEAN DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(referrer_id) REFERENCES users(user_id),
            FOREIGN KEY(referred_id) REFERENCES users(user_id)
        )
    ''')

    cursor.execute("PRAGMA table_info(users)")
    cols = [row[1] for row in cursor.fetchall()]
    if "template_name" not in cols:
        cursor.execute("ALTER TABLE users ADD COLUMN template_name TEXT DEFAULT 'DEFAULT'")

    conn.commit()
    conn.close()


def get_user(user_id: int) -> dict | None:
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute(
        'SELECT user_id, username, orders_count, balance, referral_code, referrer_id, template_name FROM users WHERE user_id = ?',
        (user_id,)
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return {
        'user_id': row[0],
        'username': row[1],
        'orders_count': row[2],
        'balance': row[3],
        'referral_code': row[4],
        'referrer_id': row[5],
        'template_name': row[6] or "DEFAULT"
    }


def create_or_update_user(user_id: int, username: str, referral_code: str = None):
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()

    cursor.execute("PRAGMA table_info(users)")
    cols = [row[1] for row in cursor.fetchall()]
    if "template_name" not in cols:
        cursor.execute("ALTER TABLE users ADD COLUMN template_name TEXT DEFAULT 'DEFAULT'")

    cursor.execute('SELECT user_id, orders_count FROM users WHERE user_id = ?', (user_id,))
    exists = cursor.fetchone()
    if exists:
        cursor.execute('UPDATE users SET username = ? WHERE user_id = ?', (username, user_id))
    else:
        referrer_id = None
        if referral_code:
            cursor.execute('SELECT user_id FROM users WHERE referral_code = ?', (referral_code,))
            found = cursor.fetchone()
            if found:
                referrer_id = found[0]
        new_referral = generate_referral_code(user_id)
        cursor.execute(
            'INSERT INTO users (user_id, username, orders_count, balance, referral_code, referrer_id, template_name) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (user_id, username, 0, 150, new_referral, referrer_id, "DEFAULT")
        )
        if referrer_id:
            try:
                cursor.execute('INSERT INTO referrals (referrer_id, referred_id) VALUES (?, ?)', (referrer_id, user_id))
            except sqlite3.IntegrityError:
                pass

    conn.commit()
    conn.close()


def set_user_template(user_id: int, template_name: str):
    # сохраняем в БД только название (без номера в начале, если есть)
    try:
        template_name = template_name[(template_name.index(' ') + 1):]
    except Exception:
        pass
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute('UPDATE users SET template_name = ? WHERE user_id = ?', (template_name, user_id))
    conn.commit()
    conn.close()


def update_balance(user_id: int, amount: int):
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute('UPDATE users SET balance = balance + ? WHERE user_id = ?', (amount, user_id))
    conn.commit()
    conn.close()


def update_orders_count(user_id: int):
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute('UPDATE users SET orders_count = orders_count + 1 WHERE user_id = ?', (user_id,))
    conn.commit()
    conn.close()


def generate_referral_code(user_id: int) -> str:
    return f"REF{user_id}{random.randint(1000, 9999)}"


def create_payment_record(payment_id: str, user_id: int, amount: int):
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute('INSERT INTO payments (payment_id, user_id, amount) VALUES (?, ?, ?)', (payment_id, user_id, amount))
    conn.commit()
    conn.close()


def update_payment_status(payment_id: str, status: str, yookassa_id: str = None):
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    if yookassa_id:
        cursor.execute('UPDATE payments SET status = ?, yookassa_id = ? WHERE payment_id = ?',
                       (status, yookassa_id, payment_id))
    else:
        cursor.execute('UPDATE payments SET status = ? WHERE payment_id = ?', (status, payment_id))
    conn.commit()
    conn.close()


def award_referral_bonus(referred_id: int):
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()

    cursor.execute('SELECT referrer_id FROM users WHERE user_id = ?', (referred_id,))
    row = cursor.fetchone()
    if not row or not row[0]:
        conn.close()
        return

    referrer_id = row[0]

    cursor.execute('SELECT bonus_credited FROM referrals WHERE referred_id = ? AND referrer_id = ?',
                   (referred_id, referrer_id))
    r = cursor.fetchone()
    if r and not r[0]:
        cursor.execute('UPDATE users SET balance = balance + 75 WHERE user_id = ?', (referrer_id,))
        cursor.execute('UPDATE referrals SET bonus_credited = 1 WHERE referred_id = ? AND referrer_id = ?',
                       (referred_id, referrer_id))
        conn.commit()
        try:
            asyncio.create_task(bot.send_message(referrer_id, "🎉 Вам начислено 75 кредитов за приглашенного друга!"))
        except Exception:
            pass

    conn.close()


# ===================== ВСПОМОГАТЕЛЬНЫЕ: n8n =====================
async def send_to_n8n(data: dict) -> dict:
    timeout = aiohttp.ClientTimeout(total=600)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(N8N_WEBHOOK_URL, json=data) as resp:
                if resp.status == 200:
                    return {"success": True}
                text = await resp.text()
                return {"success": False, "error": f"HTTP {resp.status}: {text}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def send_to_n8n_background(user_id: int, topic: str, status_message_id: int):
    user = get_user(user_id)
    template = user.get("template_name") if user else "DEFAULT"
    payload = {
        "user_id": user_id,
        "topic": topic,
        "status_message_id": status_message_id,
        "template_name": template
    }
    res = await send_to_n8n(payload)
    if not res.get("success"):
        err = res.get("error", "unknown")
        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(admin_id,
                                       f"⚠️ Ошибка n8n для user {user_id}: {err}\nТема: {topic}\nШаблон: {template}")
            except Exception:
                pass


# ===================== YOOKASSA =====================
async def create_yookassa_payment(user_id: int, amount: int, description: str) -> dict:
    if Payment is None:
        return {"error": "Yookassa library not available"}
    payment_id = f"yookassa_{user_id}_{int(datetime.now().timestamp())}"
    try:
        payment = await asyncio.to_thread(
            Payment.create,
            {
                "amount": {"value": str(amount), "currency": "RUB"},
                "confirmation": {"type": "redirect", "return_url": YOOKASSA_RETURN_URL},
                "capture": True,
                "description": description,
                "metadata": {"user_id": user_id, "bot_payment_id": payment_id},
                "receipt": {
                    "customer": {
                        "email": "user@example.com"
                    },
                    "items": [
                        {
                            "description": description,
                            "quantity": "1",
                            "amount": {"value": str(amount), "currency": "RUB"},
                            "vat_code": "1",
                            "payment_mode": "full_prepayment",
                            "payment_subject": "service"
                        }
                    ]
                },
                "test": YOOKASSA_TEST_MODE
            },
            idempotency_key=payment_id
        )
        return {
            "payment_id": payment_id,
            "yookassa_id": payment.id,
            "status": payment.status,
            "confirmation_url": payment.confirmation.confirmation_url
        }
    except Exception as e:
        return {"error": str(e)}


async def check_yookassa_payment(payment_id: str) -> dict:
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute('SELECT yookassa_id FROM payments WHERE payment_id = ?', (payment_id,))
    row = cursor.fetchone()
    conn.close()
    if not row or not row[0]:
        return {"success": False, "error": "payment not found"}
    yookassa_id = row[0]
    if Payment is None:
        return {"success": False, "error": "yookassa lib not available"}
    try:
        payment = await asyncio.to_thread(Payment.find_one, yookassa_id)
        return {"success": True, "status": payment.status}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ===================== ЛИЧНЫЙ КАБИНЕТ / ШАБЛОНЫ =====================
TEMPLATE_NAMES = [
    "1. Fabio", "2. Adam", "3. Aurora", "4. Angelica", "5. Gradient",
    "6. Daniel", "7. Creativa", "8. Monarch", "9. Nebula", "10. Serene",
    "11. Bruno", "12. Clyde", "13. Eddy", "14. Felix", "15. Iris",
    "16. Lavender", "17. Marina", "18. Monolith", "19. Nexus", "20. Default"
]
TEMPLATES_PER_PAGE = 6


def get_template_keyboard(page: int = 0) -> InlineKeyboardMarkup:
    total = len(TEMPLATE_NAMES)
    start = page * TEMPLATES_PER_PAGE
    end = min(start + TEMPLATES_PER_PAGE, total)
    rows = []

    row = []
    for idx in range(start, end):
        btn = InlineKeyboardButton(text=TEMPLATE_NAMES[idx], callback_data=f"template_sel:{idx + 1}")
        row.append(btn)
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"tpl_page:{page - 1}"))
    if end < total:
        nav.append(InlineKeyboardButton(text="➡️ Далее", callback_data=f"tpl_page:{page + 1}"))
    if nav:
        rows.append(nav)

    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="main_menu")])

    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    user_id = message.from_user.id
    username = message.from_user.username or str(user_id)

    referral_code = None
    parts = (message.text or "").split()
    if len(parts) > 1:
        referral_code = parts[1]

    create_or_update_user(user_id, username, referral_code)
    user = get_user(user_id)

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎨 Сделать презентацию", callback_data="create_presentation")],
        [InlineKeyboardButton(text="👤 Личный кабинет", callback_data="personal_account")]
    ])

    text = (
        "👋 Добро пожаловать!\nЯ — бот, который создаёт презентации за 3 минуты. Просто напиши, о чём тебе нужна презентация, и я всё сделаю.\n"
        f"Стоимость одной — {PRESENTATION_PRICE} ₽.\nГотов? Нажми кнопку 👇"
    )

    if user and user["orders_count"] == 0:
        text += "\n\n🎁 Также, у тебя есть возможность создать 1 презентацию бесплатно!"

    await message.answer(text, reply_markup=keyboard)
    await state.clear()


# ===================== ЛИЧНЫЙ КАБИНЕТ =====================
@dp.callback_query(F.data == "personal_account")
async def personal_account(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    user = get_user(user_id)

    if not user:
        await callback.answer("❌ Пользователь не найден")
        return

    balance = user['balance']
    orders_count = user['orders_count']
    referral_code = user['referral_code']
    template_name = user.get('template_name') or "DEFAULT"

    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute('SELECT COUNT(*) FROM referrals WHERE referrer_id = ?', (user_id,))
    referrals_count = cursor.fetchone()[0]
    conn.close()

    text = (
        "👤 <b>Личный кабинет</b>\n\n"
        f"💰 <b>Баланс:</b> {balance} кредитов\n"
        f"📦 <b>Заказов:</b> {orders_count}\n"
        f"👥 <b>Приглашено друзей:</b> {referrals_count}\n"
        f"📎 <b>Реферальный код:</b> {referral_code}\n"
        f"🎨 <b>Текущий шаблон:</b> {template_name}\n\n"
        f"🔗 <b>Реферальная ссылка:</b>\n"
        f"https://t.me/fastslides_bot?start={referral_code}"
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎨 Создать презентацию", callback_data="create_presentation")],
        [InlineKeyboardButton(text="💸 Пополнить баланс", callback_data="topup_balance")],
        [InlineKeyboardButton(text="👥 Реферальная программа", callback_data="referral_program")],
        [InlineKeyboardButton(text="⚙️ Тех. поддержка", callback_data="support")],
        [InlineKeyboardButton(text="🔙 На главную", callback_data="main_menu")]
    ])

    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
    except Exception:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=keyboard)
    await callback.answer()


@dp.callback_query(F.data == "support")
async def support_callback(callback: CallbackQuery):
    text = "Если возникли какие-нибудь проблемы, можно обратиться за помощью к @kir_finances"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Назад", callback_data="personal_account")]
    ])
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except Exception:
        await callback.message.answer(text, reply_markup=keyboard)
    await callback.answer()


@dp.message(Command("support"))
async def support_command(message: Message):
    text = "Если возникли какие-нибудь проблемы, можно обратиться за помощью к @kir_finances"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Назад", callback_data="personal_account")]
    ])
    await message.answer(text, reply_markup=keyboard)


@dp.callback_query(F.data == "referral_program")
async def referral_program(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = get_user(user_id)
    referral_code = user['referral_code'] if user else generate_referral_code(user_id)

    text = (
        "👥 <b>Реферальная программа</b>\n\n"
        "💵 Приглашайте друзей и получайте бонусы!\n\n"
        "🔹 За каждого приглашенного друга, который сделал заказ или пополнил баланс, "
        "вы получаете <b>75 кредитов</b>\n\n"
        "🔹 Ваша реферальная ссылка:\n"
        f"https://t.me/fastslides_bot?start={referral_code}"
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Назад", callback_data="personal_account")]
    ])

    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
    await callback.answer()


@dp.callback_query(F.data == "topup_balance")
async def topup_balance(callback: CallbackQuery):
    text = (
        "💸 <b>Пополнение баланса</b>\n\n"
        "1 кредит = 1 рубль\n"
        f"Минимальная сумма для заказа: {PRESENTATION_PRICE} кредитов\n\n"
        "Выберите сумму для пополнения:"
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="150 кредитов", callback_data="topup_150"),
            InlineKeyboardButton(text="300 кредитов", callback_data="topup_300")
        ],
        [
            InlineKeyboardButton(text="500 кредитов", callback_data="topup_500"),
            InlineKeyboardButton(text="1000 кредитов", callback_data="topup_1000")
        ],
        [InlineKeyboardButton(text="🔙 Назад", callback_data="personal_account")]
    ])

    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
    await callback.answer()


# ===================== ОПЛАТА ЧЕРЕЗ ЮКАССУ =====================
@dp.callback_query(F.data.startswith("topup_"))
async def process_topup(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if data.get('processing_topup'):
        await callback.answer("⌛ Запрос уже обрабатывается")
        return
    await state.update_data(processing_topup=True)
    asyncio.create_task(set_temporary_flag(state, 'processing_topup', 30))
    user_id = callback.from_user.id
    amount_str = callback.data.replace('topup_', '')
    try:
        amount = int(amount_str)
    except ValueError:
        await callback.answer('❌ Неверная сумма')
        await state.update_data(processing_topup=False)
        return

    # создаём платёж
    payment_data = await create_yookassa_payment(
        user_id=user_id,
        amount=amount,
        description=f'Пополнение баланса на {amount} кредитов'
    )
    if 'error' in payment_data:
        await callback.message.answer(f"❌ Ошибка при создании платежа: {payment_data.get('error')}")
        await state.update_data(processing_topup=False)
        return

    create_payment_record(payment_id=payment_data['payment_id'], user_id=user_id, amount=amount)
    update_payment_status(payment_id=payment_data['payment_id'], status=payment_data.get('status'),
                          yookassa_id=payment_data.get('yookassa_id'))
    await state.update_data(payment_id=payment_data['payment_id'], amount=amount)

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='💳 Оплатить', url=payment_data['confirmation_url'])],
        [InlineKeyboardButton(text='✅ Я оплатил', callback_data='check_payment')],
        [InlineKeyboardButton(text='👤 Личный кабинет', callback_data='personal_account')],
        [InlineKeyboardButton(text='❌ Отменить оплату', callback_data='cancel_payment')]
    ])
    await callback.message.answer(
        f"💸 Для пополнения на <b>{amount} кредитов</b>:\n"
        "1. Нажмите '💳 Оплатить'\n"
        "2. Оплатите счёт\n"
        "3. Вернитесь в бот и нажмите '✅ Я оплатил'",
        parse_mode='HTML',
        reply_markup=keyboard
    )
    await state.set_state(UserStates.waiting_for_payment)
    await state.update_data(processing_topup=False)
    await callback.answer()


@dp.callback_query(UserStates.waiting_for_payment, F.data == "check_payment")
async def check_payment(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if data.get("processing_check"):
        await callback.answer("⌛ Проверка уже выполняется")
        return
    await state.update_data(processing_check=True)
    asyncio.create_task(set_temporary_flag(state, "processing_check", 30))

    user_id = callback.from_user.id
    payment_id = data.get("payment_id")
    if not payment_id:
        await callback.message.answer("❌ Данные платежа не найдены")
        await state.update_data(processing_check=False)
        await state.clear()
        await callback.answer()
        return

    payment_status = await check_yookassa_payment(payment_id)
    if payment_status.get("success") and payment_status.get("status") == "succeeded":
        amount = data.get("amount", 0)
        update_balance(user_id, amount)
        update_payment_status(payment_id, "completed")
        award_referral_bonus(user_id)
        await callback.message.answer(f"✅ Баланс успешно пополнен на {amount} кредитов!")
        await state.clear()
    elif payment_status.get("success") and payment_status.get("status") in ["pending", "waiting_for_capture"]:
        await callback.answer("⌛ Платеж ещё не прошёл")
    else:
        await callback.message.answer("❌ Платеж не прошёл. Статус: {}".format(payment_status.get("status", "unknown")))
        await state.clear()

    await state.update_data(processing_check=False)
    await callback.answer()


@dp.callback_query(UserStates.waiting_for_payment, F.data == "cancel_payment")
async def cancel_payment(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    payment_id = data.get("payment_id")
    if payment_id:
        update_payment_status(payment_id, "canceled")
    await callback.message.answer("❌ Оплата отменена")
    await state.clear()
    await callback.answer()


# ===================== ШАБЛОНЫ / СОЗДАНИЕ ПРЕЗЕНТАЦИИ =====================
@dp.callback_query(F.data == "create_presentation")
async def create_presentation(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    user = get_user(user_id)
    if not user:
        await callback.answer("❌ Пользователь не найден")
        return

    balance = user['balance']
    if balance < PRESENTATION_PRICE:
        text = (
            "❌ <b>Недостаточно средств!</b>\n\n"
            f"Для создания презентации нужно {PRESENTATION_PRICE} кредитов.\n"
            f"Ваш баланс: {balance} кредитов.\n\n"
            "Пополните баланс или воспользуйтесь реферальной программой."
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💸 Пополнить баланс", callback_data="topup_balance")],
            [InlineKeyboardButton(text="👥 Реферальная программа", callback_data="referral_program")],
            [InlineKeyboardButton(text="🔙 На главную", callback_data="main_menu")]
        ])
        try:
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
        except Exception:
            await callback.message.answer(text, parse_mode="HTML", reply_markup=keyboard)
        await callback.answer()
        return

    text = ("Вы можете выбрать нужный Вам шаблон для презентации. "
            "Ознакомиться со всеми шаблонами можно по ссылке: "
            "https://telegra.ph/SHablony-dlya-sozdaniya-prezentacij-fastslides-bot-09-15.")
    try:
        sent = await callback.message.answer(text, reply_markup=get_template_keyboard(0))
    except Exception:
        sent = await callback.message.answer(text, reply_markup=get_template_keyboard(0))

    await state.set_state(UserStates.waiting_for_template)
    await state.update_data(template_page=0)
    await callback.answer()


@dp.callback_query(UserStates.waiting_for_template, F.data.startswith("tpl_page:"))
async def change_template_page(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":", 1)[1])
    await state.update_data(template_page=page)
    try:
        await callback.message.edit_reply_markup(reply_markup=get_template_keyboard(page))
    except Exception:
        await callback.message.answer("Выберите шаблон:", reply_markup=get_template_keyboard(page))
    await callback.answer()


@dp.callback_query(UserStates.waiting_for_template, F.data.startswith("template_sel:"))
async def select_template(callback: CallbackQuery, state: FSMContext):
    idx = int(callback.data.split(":", 1)[1])
    if idx < 1 or idx > len(TEMPLATE_NAMES):
        await callback.answer("❌ Некорректный номер шаблона")
        return
    template = TEMPLATE_NAMES[idx - 1]
    await state.update_data(selected_template=template)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да", callback_data="confirm_template"),
         InlineKeyboardButton(text="✏️ Изменить", callback_data="change_template")]
    ])
    await callback.message.answer(f"Шаблон сохранен, вы выбрали <b>{template}</b>. Всё верно?", parse_mode="HTML",
                                  reply_markup=kb)
    await state.set_state(UserStates.confirm_template)
    await callback.answer()


@dp.callback_query(UserStates.confirm_template, F.data == "change_template")
async def change_template_again(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    page = data.get("template_page", 0)
    try:
        await callback.message.answer("Выберите шаблон заново:", reply_markup=get_template_keyboard(page))
    except Exception:
        await callback.message.answer("Выберите шаблон заново:", reply_markup=get_template_keyboard(0))
        await state.update_data(template_page=0)
    await state.set_state(UserStates.waiting_for_template)
    await callback.answer()


@dp.callback_query(UserStates.confirm_template, F.data == "confirm_template")
async def confirm_template_choice(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    template = data.get("selected_template")
    if not template:
        await callback.answer("❌ Вы не выбрали шаблон")
        return
    set_user_template(callback.from_user.id, template)
    await callback.message.answer("Теперь введите тему для презентации:")
    await state.set_state(UserStates.waiting_for_topic)
    await callback.answer()


@dp.message(UserStates.waiting_for_topic)
async def process_topic(message: Message, state: FSMContext):
    topic = (message.text or "").strip()
    await state.update_data(topic=topic)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить", callback_data="confirm_topic"),
         InlineKeyboardButton(text="✏️ Изменить", callback_data="change_topic")]
    ])
    await message.answer(
        f"🔍 Проверьте тему презентации:\n\n<b>{topic}</b>\n\n"
        "Всё верно? Помните, что отменить генерацию после подтверждения нельзя!",
        parse_mode="HTML",
        reply_markup=keyboard
    )
    await state.set_state(UserStates.confirm_topic)


@dp.callback_query(UserStates.confirm_topic, F.data == "change_topic")
async def change_topic(callback: CallbackQuery, state: FSMContext):
    await callback.message.answer("✏️ Введите новую тему для презентации:")
    await state.set_state(UserStates.waiting_for_topic)
    await callback.answer()


@dp.callback_query(UserStates.confirm_topic, F.data == "confirm_topic")
async def confirm_topic(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if data.get("processing_topic"):
        await callback.answer("⌛ Уже отправляем в генерацию")
        return
    await state.update_data(processing_topic=True)
    asyncio.create_task(set_temporary_flag(state, "processing_topic", 30))

    user_id = callback.from_user.id
    topic = data.get("topic", "")
    update_balance(user_id, -PRESENTATION_PRICE)
    update_orders_count(user_id)
    award_referral_bonus(user_id)
    status_msg = await callback.message.answer(
        "🔄 Презентация генерируется...\n⏱ Ожидайте, это может занять несколько минут")
    asyncio.create_task(send_to_n8n_background(user_id, topic, status_msg.message_id))
    await state.clear()
    await callback.answer()


# ===================== АДМИН =====================
@dp.message(Command("topup_user_balance"))
async def topup_user_balance(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Доступ запрещен!")
        return

    parts = message.text.strip().split()
    if len(parts) != 3:
        await message.answer("⚠️ Использование: /topup_user_balance <user_id> <amount>")
        return

    try:
        target_user_id = int(parts[1])
        amount = int(parts[2])
    except ValueError:
        await message.answer("❌ user_id и amount должны быть числами")
        return

    user = get_user(target_user_id)
    if not user:
        await message.answer(f"❌ Пользователь с ID {target_user_id} не найден в базе")
        return

    update_balance(target_user_id, amount)
    await message.answer(f"✅ Баланс пользователя {target_user_id} пополнен на {amount} кредитов!")


@dp.message(Command("admin"))
async def admin_panel(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Доступ запрещен!")
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Сделать рассылку", callback_data="admin_broadcast")],
        [InlineKeyboardButton(text="📊 Статистика бота", callback_data="admin_stats")]
    ])

    await message.answer("👑 Админ панель", reply_markup=keyboard)


@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_callback(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("⛔ Доступ запрещен!")
        return
    await callback.message.answer("✉️ Введите текст для рассылки:")
    await state.set_state(UserStates.waiting_for_broadcast)
    await callback.answer()


@dp.callback_query(F.data == "admin_stats")
async def admin_stats_callback(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("⛔ Доступ запрещен!")
        return

    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM users")
    users_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM payments WHERE status = 'completed'")
    payments_count = cursor.fetchone()[0]
    cursor.execute("SELECT SUM(amount) FROM payments WHERE status = 'completed'")
    payments_sum = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM referrals")
    referrals_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM referrals WHERE bonus_credited = 1")
    referrals_bonus_count = cursor.fetchone()[0]
    conn.close()

    text = (
        "📊 <b>Статистика бота</b>\n\n"
        f"👥 Пользователей: <b>{users_count}</b>\n"
        f"💳 Успешных платежей: <b>{payments_count}</b>\n"
        f"💰 Сумма платежей: <b>{payments_sum} кредитов</b>\n"
        f"👥 Приглашено пользователей: <b>{referrals_count}</b>\n"
        f"🎁 Начислено реферальных бонусов: <b>{referrals_bonus_count}</b>"
    )
    await callback.message.answer(text, parse_mode="HTML")
    await callback.answer()


@dp.message(UserStates.waiting_for_broadcast)
async def process_broadcast(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Доступ запрещен!")
        await state.clear()
        return

    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT user_id FROM users")
    users = cursor.fetchall()
    conn.close()

    success = failed = deleted = 0
    for (uid,) in users:
        try:
            await bot.send_message(uid, message.text)
            success += 1
            await asyncio.sleep(0.05)
        except Exception as e:
            failed += 1
            if "bot was blocked" in str(e).lower() or "user is deactivated" in str(e).lower():
                conn = sqlite3.connect(DATABASE_NAME)
                cursor = conn.cursor()
                cursor.execute("DELETE FROM users WHERE user_id = ?", (uid,))
                conn.commit()
                conn.close()
                deleted += 1

    await message.answer(
        f"📢 Рассылка завершена!\n✅ Успешно: {success}\n❌ Не доставлено: {failed}\n👤 Удалено неактивных: {deleted}")
    await state.clear()


@dp.callback_query()
async def handle_other_callbacks(callback: CallbackQuery):
    if callback.data == "main_menu":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎨 Сделать презентацию", callback_data="create_presentation")],
            [InlineKeyboardButton(text="👤 Личный кабинет", callback_data="personal_account")]
        ])
        try:
            await callback.message.edit_text(
                "👋 Добро пожаловать!\nЯ — бот, который создаёт презентации за 3 минуты. "
                "Просто напиши, о чём тебе нужна презентация, и я всё сделаю.\n"
                f"Стоимость одной — {PRESENTATION_PRICE} ₽.\nГотов? Нажми кнопку 👇",
                reply_markup=keyboard
            )
        except Exception:
            await callback.message.answer(
                "👋 Добро пожаловать!\nЯ — бот, который создаёт презентации за 3 минуты. "
                "Просто напиши, о чём тебе нужна презентация, и я всё сделаю.\n"
                f"Стоимость одной — {PRESENTATION_PRICE} ₽.\nГотов? Нажми кнопку 👇",
                reply_markup=keyboard
            )
        await callback.answer()
    else:
        await callback.answer("⚠️ Действие не реализовано")


# ===================== ФОНОВАЯ ПРОВЕРКА БЕСПЛАТНОЙ ПРЕЗЕНТАЦИИ =====================
async def notify_free_presentation():
    while True:
        conn = sqlite3.connect(DATABASE_NAME)
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM users WHERE orders_count = 0")
        users = cursor.fetchall()
        conn.close()

        for (uid,) in users:
            try:
                keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎨 Сделать презентацию", callback_data="create_presentation")]
                ])
                await bot.send_message(uid, "🎁 У тебя есть возможность сгенерировать 1 презентацию БЕСПЛАТНО!", reply_markup=keyboard)
                await asyncio.sleep(0.05)
            except Exception as e:
                if "bot was blocked" in str(e).lower() or "user is deactivated" in str(e).lower():
                    conn = sqlite3.connect(DATABASE_NAME)
                    cursor = conn.cursor()
                    cursor.execute("DELETE FROM users WHERE user_id = ?", (uid,))
                    conn.commit()
                    conn.close()

        await asyncio.sleep(3 * 24 * 60 * 60)


# ===================== Запуск бота =====================
async def main():
    init_db()
    print("🤖 Бот запущен!")
    asyncio.create_task(notify_free_presentation())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
