import os
import json
import time
import threading
import logging
import hashlib
import secrets
import string
from datetime import datetime, timedelta
import re
import requests
from flask import Flask, request, jsonify, render_template, session
from flask_cors import CORS
import telebot
from functools import wraps

# ====================================================
# НАСТРОЙКА ЛОГГИРОВАНИЯ
# ====================================================

LOG_DIR = 'logs'
if not os.path.exists(LOG_DIR):
    os.makedirs(LOG_DIR)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(LOG_DIR, 'bot.log'), encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

logger.info("=========================================")
logger.info("📝 СИСТЕМА ЛОГИРОВАНИЯ ЗАПУЩЕНА")
logger.info(f"   Время: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
logger.info("=========================================")

# ====================================================
# КОНСТАНТЫ
# ====================================================

TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')
if not TOKEN:
    logger.error("❌ ТОКЕН НЕ НАЙДЕН! Добавьте TELEGRAM_BOT_TOKEN в переменные окружения")
    exit(1)

CRYPTOBOT_TOKEN = os.environ.get('CRYPTOBOT_TOKEN', '')
BASE_URL = os.environ.get('BASE_URL', 'https://nexus-bot.onrender.com')
PORT = int(os.environ.get('PORT', 5000))

DB_FILE = 'database.json'
RESPONSE_FILE = 'response.txt'
BACKUP_DIR = 'backups'
TRIAL_DAYS = 7

if not os.path.exists(BACKUP_DIR):
    os.makedirs(BACKUP_DIR)

SUBSCRIPTION_PLANS = {
    '1m': {'months': 1, 'price_usd': 49.99, 'price_rub': 4999, 'label': '1 месяц', 'discount': 0, 'days': 30},
    '3m': {'months': 3, 'price_usd': 119.99, 'price_rub': 11999, 'label': '3 месяца', 'discount': 20, 'days': 90},
    '6m': {'months': 6, 'price_usd': 199.99, 'price_rub': 19999, 'label': '6 месяцев', 'discount': 33, 'days': 180},
    '12m': {'months': 12, 'price_usd': 349.99, 'price_rub': 34999, 'label': '12 месяцев', 'discount': 42, 'days': 365}
}

PLATFORMS = {
    'wildberries': {
        'name': 'Wildberries',
        'emoji': '🟣',
        'api_url': 'https://card.wb.ru/cards/v1/detail?appType=1&curr=rub&dest=-1257786&spp=30&nm='
    },
    'ozon': {
        'name': 'Ozon',
        'emoji': '🟢',
        'api_url': 'https://api-seller.ozon.ru/v3/product/info/list'
    }
}

user_states = {}
pending_alerts = {}
subscription_requests = {}
temp_passwords = {}
pending_ozon_keys = {}

# ====================================================
# БАЗА ДАННЫХ
# ====================================================

def load_db():
    try:
        if not os.path.exists(DB_FILE):
            return {}
        with open(DB_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        logger.error(f"❌ Ошибка парсинга JSON: {e}")
        if os.path.exists(DB_FILE):
            backup_file = f"{DB_FILE}.corrupted_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            import shutil
            shutil.copy2(DB_FILE, backup_file)
            logger.info(f"📁 Поврежденный файл сохранен как {backup_file}")
        return {}
    except Exception as e:
        logger.error(f"❌ Ошибка загрузки БД: {e}")
        return {}

def save_db(db_data):
    try:
        if os.path.exists(DB_FILE):
            import shutil
            backup_file = f"{DB_FILE}.backup"
            try:
                shutil.copy2(DB_FILE, backup_file)
            except:
                pass
        
        with open(DB_FILE, 'w', encoding='utf-8') as f:
            json.dump(db_data, f, indent=4, ensure_ascii=False)
        return True
    except Exception as e:
        logger.error(f"❌ Ошибка сохранения БД: {e}")
        return False

# ====================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ====================================================

def hash_password(password):
    salt = "NEXUS_SALT_2026"
    return hashlib.sha256((password + salt).encode()).hexdigest()

def validate_password(password):
    if len(password) < 6:
        return False, "Пароль должен содержать минимум 6 символов"
    if len(password) > 30:
        return False, "Пароль должен содержать максимум 30 символов"
    if not re.search(r'[A-Za-z]', password):
        return False, "Пароль должен содержать хотя бы одну букву"
    if not re.search(r'[0-9]', password):
        return False, "Пароль должен содержать хотя бы одну цифру"
    return True, "OK"

def validate_article(article):
    if not article:
        return False
    if not article.isdigit():
        return False
    if len(article) < 5 or len(article) > 15:
        return False
    return True

def get_subscription_status(chat_id):
    db = load_db()
    if chat_id not in db:
        return None
    user_data = db[chat_id]
    if 'subscription_end' in user_data:
        try:
            end_date = datetime.strptime(user_data['subscription_end'], "%Y-%m-%d")
            days_left = (end_date - datetime.now()).days
            if days_left < 0:
                return "expired", 0
            elif days_left < 3:
                return "expiring_soon", days_left
            else:
                return "active", days_left
        except:
            pass
    return "active", 999

def extend_subscription(chat_id, days_to_add):
    db = load_db()
    if chat_id not in db:
        return False
    try:
        current_end = db[chat_id].get('subscription_end')
        if current_end:
            end_date = datetime.strptime(current_end, "%Y-%m-%d")
            if end_date < datetime.now():
                end_date = datetime.now()
        else:
            end_date = datetime.now()
        new_end = end_date + timedelta(days=days_to_add)
        db[chat_id]['subscription_end'] = new_end.strftime("%Y-%m-%d")
        db[chat_id]['last_active'] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return save_db(db)
    except Exception as e:
        logger.error(f"❌ Ошибка продления подписки: {e}")
        return False

# ====================================================
# ФУНКЦИИ ДЛЯ РАБОТЫ С ПЛАТФОРМАМИ
# ====================================================

def get_product_info_wildberries(article):
    try:
        url = f"https://card.wb.ru/cards/v1/detail?appType=1&curr=rub&dest=-1257786&spp=30&nm={article}"
        response = requests.get(url, timeout=10)
        if response.status_code == 200:
            data = response.json()
            if data.get('data', {}).get('products'):
                product = data['data']['products'][0]
                brand = product.get('brand', 'Неизвестный бренд')
                name = product.get('name', 'Неизвестный товар')
                price = 0
                if product.get('sizes') and product['sizes'][0].get('price'):
                    price = product['sizes'][0]['price'].get('basic', 0) // 100
                return {
                    'name': f"{brand} {name}",
                    'price': price,
                    'brand': brand,
                    'platform': 'wildberries'
                }
        return None
    except Exception as e:
        logger.error(f"❌ Ошибка WB {article}: {e}")
        return None

def get_product_info_ozon(article, client_id, api_key):
    try:
        url = "https://api-seller.ozon.ru/v3/product/info/list"
        headers = {
            "Client-Id": str(client_id),
            "Api-Key": api_key,
            "Content-Type": "application/json"
        }
        payload = {"product_id": [int(article)]}
        response = requests.post(url, json=payload, headers=headers, timeout=30)
        if response.status_code == 200:
            data = response.json()
            if data.get('result'):
                product = data['result'][0]
                brand = product.get('brand', {}).get('name', 'Неизвестный бренд')
                name = product.get('name', 'Неизвестный товар')
                price = float(product.get('price', 0))
                return {
                    'name': f"{brand} {name}",
                    'price': price,
                    'brand': brand,
                    'platform': 'ozon'
                }
        return None
    except Exception as e:
        logger.error(f"❌ Ошибка Ozon {article}: {e}")
        return None

# ====================================================
# ФУНКЦИИ МОНИТОРИНГА ЦЕН (СКАНЕР)
# ====================================================

def check_wildberries(chat_id, my_art, comp_art):
    try:
        my_url = f"https://card.wb.ru/cards/v1/detail?appType=1&curr=rub&dest=-1257786&spp=30&nm={my_art}"
        my_response = requests.get(my_url, timeout=10)
        if my_response.status_code != 200:
            return
        my_data = my_response.json()
        if not my_data.get('data', {}).get('products'):
            return
        my_product = my_data['data']['products'][0]
        
        comp_url = f"https://card.wb.ru/cards/v1/detail?appType=1&curr=rub&dest=-1257786&spp=30&nm={comp_art}"
        comp_response = requests.get(comp_url, timeout=10)
        if comp_response.status_code != 200:
            return
        comp_data = comp_response.json()
        if not comp_data.get('data', {}).get('products'):
            return
        comp_product = comp_data['data']['products'][0]
        
        brand = my_product.get('brand', 'Неизвестный бренд')
        title = my_product.get('name', 'Неизвестный товар')
        full_name = f"{brand} {title}".strip()
        
        my_price = 0
        comp_price = 0
        if my_product.get('sizes') and my_product['sizes'][0].get('price'):
            my_price = my_product['sizes'][0]['price'].get('basic', 0) // 100
        if comp_product.get('sizes') and comp_product['sizes'][0].get('price'):
            comp_price = comp_product['sizes'][0]['price'].get('basic', 0) // 100
        
        logger.info(f"[WB] {chat_id} | {full_name} | Моя: {my_price} руб. | Конкурент: {comp_price} руб.")
        
        if comp_price > 0 and my_price > 0 and comp_price < my_price:
            recommended_price = comp_price - 10
            if recommended_price < 1:
                recommended_price = 1
            
            alert_message = (
                f"🔔 <b>NEXUS AI | Аналитический отчет (Wildberries)</b>\n"
                "────────────────────────\n"
                f"📦 <b>Товар:</b> {full_name}\n"
                f"🔢 <b>Артикул:</b> {my_art}\n\n"
                "⚠️ <b>Зафиксировано снижение цены у конкурента!</b>\n\n"
                f"💰 <b>Ваша цена:</b> {my_price} руб.\n"
                f"💰 <b>Цена конкурента:</b> {comp_price} руб.\n"
                f"💡 <b>Рекомендация:</b> Снизить до {recommended_price} руб.\n\n"
                "Ожидание подтверждения:"
            )
            
            bot.send_message(
                chat_id,
                alert_message,
                parse_mode="HTML",
                reply_markup=create_control_keyboard()
            )
            logger.info(f"📨 Уведомление отправлено {chat_id} (WB)")
    except Exception as e:
        logger.error(f"❌ Ошибка WB {my_art}: {e}")

def check_ozon(chat_id, my_art, comp_art, client_id, api_key):
    try:
        if not client_id or not api_key:
            return
        url = "https://api-seller.ozon.ru/v3/product/info/list"
        headers = {
            "Client-Id": str(client_id),
            "Api-Key": api_key,
            "Content-Type": "application/json"
        }
        my_payload = {"product_id": [int(my_art)]}
        my_response = requests.post(url, json=my_payload, headers=headers, timeout=30)
        if my_response.status_code != 200:
            return
        my_data = my_response.json()
        if not my_data.get('result'):
            return
        my_product = my_data['result'][0]
        
        comp_payload = {"product_id": [int(comp_art)]}
        comp_response = requests.post(url, json=comp_payload, headers=headers, timeout=30)
        if comp_response.status_code != 200:
            return
        comp_data = comp_response.json()
        if not comp_data.get('result'):
            return
        comp_product = comp_data['result'][0]
        
        brand = my_product.get('brand', {}).get('name', 'Неизвестный бренд')
        name = my_product.get('name', 'Неизвестный товар')
        full_name = f"{brand} {name}".strip()
        
        my_price = float(my_product.get('price', 0))
        comp_price = float(comp_product.get('price', 0))
        
        logger.info(f"[Ozon] {chat_id} | {full_name} | Моя: {my_price} руб. | Конкурент: {comp_price} руб.")
        
        if comp_price > 0 and my_price > 0 and comp_price < my_price:
            recommended_price = int(comp_price - 10)
            if recommended_price < 1:
                recommended_price = 1
            
            alert_message = (
                f"🔔 <b>NEXUS AI | Аналитический отчет (Ozon)</b>\n"
                "────────────────────────\n"
                f"📦 <b>Товар:</b> {full_name}\n"
                f"🔢 <b>Артикул:</b> {my_art}\n\n"
                "⚠️ <b>Зафиксировано снижение цены у конкурента!</b>\n\n"
                f"💰 <b>Ваша цена:</b> {int(my_price)} руб.\n"
                f"💰 <b>Цена конкурента:</b> {int(comp_price)} руб.\n"
                f"💡 <b>Рекомендация:</b> Снизить до {recommended_price} руб.\n\n"
                "Ожидание подтверждения:"
            )
            
            bot.send_message(
                chat_id,
                alert_message,
                parse_mode="HTML",
                reply_markup=create_control_keyboard()
            )
            logger.info(f"📨 Уведомление отправлено {chat_id} (Ozon)")
    except Exception as e:
        logger.error(f"❌ Ошибка Ozon {my_art}: {e}")

def scanner_loop():
    logger.info("🔄 Сканер цен запущен")
    while True:
        try:
            db = load_db()
            logger.info(f"🔄 Начало сканирования. Пользователей: {len(db)}")
            for chat_id, user_data in db.items():
                status, _ = get_subscription_status(chat_id)
                if status == "expired":
                    continue
                if 'products' not in user_data:
                    continue
                for article, product in user_data['products'].items():
                    platform = product.get('platform', 'wildberries')
                    competitors = product.get('competitors', [])
                    if not competitors:
                        continue
                    for comp in competitors:
                        if platform == 'wildberries':
                            check_wildberries(chat_id, article, comp)
                        elif platform == 'ozon':
                            check_ozon(
                                chat_id, article, comp,
                                user_data.get('ozon_client_id'),
                                user_data.get('ozon_api_key')
                            )
                        time.sleep(1.5)
            logger.info(f"🔄 Сканирование завершено. Ожидание 30 секунд...")
            time.sleep(30)
        except Exception as e:
            logger.error(f"❌ Ошибка сканера: {e}")
            time.sleep(30)

# ====================================================
# CRYPTOBOT ИНТЕГРАЦИЯ
# ====================================================

def create_crypto_invoice(chat_id, plan_key):
    try:
        plan = SUBSCRIPTION_PLANS.get(plan_key)
        if not plan:
            return None
        if not CRYPTOBOT_TOKEN:
            logger.error("❌ CRYPTOBOT_TOKEN не установлен!")
            return None
        url = "https://pay.crypt.bot/api/createInvoice"
        headers = {
            "Crypto-Pay-API-Token": CRYPTOBOT_TOKEN,
            "Content-Type": "application/json"
        }
        data = {
            "asset": "USDT",
            "amount": plan['price_usd'],
            "description": f"NEXUS AI - {plan['label']} подписки",
            "payload": f"{chat_id}:{plan_key}",
            "expires_in": 3600,
            "paid_btn_name": "callback",
            "paid_btn_url": "https://t.me/nexus_aiskinet_bot"
        }
        response = requests.post(url, headers=headers, json=data, timeout=30)
        if response.status_code == 200:
            result = response.json()
            if result.get('ok'):
                logger.info(f"💳 Счет создан для {chat_id}: {plan['label']} - {plan['price_usd']} USDT")
                return result['result']['bot_invoice_url']
        logger.error(f"❌ Ошибка создания счета: {response.text}")
        return None
    except Exception as e:
        logger.error(f"❌ Ошибка создания счета в CryptoBot: {e}")
        return None

# ====================================================
# КЛАВИАТУРЫ БОТА
# ====================================================

def get_mini_app_keyboard():
    markup = telebot.types.InlineKeyboardMarkup()
    btn = telebot.types.InlineKeyboardButton(
        "📱 Открыть приложение",
        web_app=telebot.types.WebAppInfo(url=f"{BASE_URL}/app")
    )
    markup.add(btn)
    return markup

def create_control_keyboard():
    markup = telebot.types.InlineKeyboardMarkup(row_width=2)
    btn_apply = telebot.types.InlineKeyboardButton('🔹 Снизить цену', callback_data='price_apply')
    btn_ignore = telebot.types.InlineKeyboardButton('🔸 Игнорировать', callback_data='price_ignore')
    markup.add(btn_apply, btn_ignore)
    return markup

# ====================================================
# БОТ
# ====================================================

bot = telebot.TeleBot(TOKEN)

@bot.message_handler(commands=['start'])
def start_command(message):
    chat_id = str(message.chat.id)
    db = load_db()
    
    if chat_id not in db:
        db[chat_id] = {
            "password": None,
            "platforms": [],
            "products": {},
            "registration_date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "last_active": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "subscription_end": (datetime.now() + timedelta(days=TRIAL_DAYS)).strftime("%Y-%m-%d"),
            "trial_used": True,
            "agreement_accepted": False,
            "auto_renew": False,
            "purchase_date": None
        }
        save_db(db)
        logger.info(f"🆕 Новый пользователь создан: {chat_id}")
    
    welcome_text = (
        "🤖 <b>NEXUS AI</b>\n\n"
        "Автоматическая защита маржинальности селлеров.\n\n"
        "📊 <b>Возможности:</b>\n"
        "• Мониторинг цен 24/7 (Wildberries, Ozon)\n"
        "• Мгновенные уведомления о демпинге\n"
        "• Аналитика и графики\n"
        "• Управление товарами и конкурентами\n\n"
        f"🔓 <b>Бесплатный период: {TRIAL_DAYS} дней</b>\n\n"
        "👇 Нажмите кнопку, чтобы открыть приложение"
    )
    
    bot.send_message(
        chat_id,
        welcome_text,
        parse_mode="HTML",
        reply_markup=get_mini_app_keyboard()
    )

@bot.message_handler(commands=['help'])
def help_command(message):
    bot.send_message(
        message.chat.id,
        "📚 <b>Помощь</b>\n\n"
        "/start — открыть приложение\n"
        "/help — эта справка\n\n"
        "Поддержка: @nxs_system",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: True)
def handle_query(call):
    chat_id = str(call.message.chat.id)
    
    if call.data == 'price_apply':
        try:
            with open(RESPONSE_FILE, 'w', encoding='utf-8') as f:
                f.write('APPLY_PRICE')
            bot.answer_callback_query(call.id, text='✅ Цена снижена')
            bot.edit_message_text("✅ Цена снижена по API", chat_id, call.message.message_id)
            logger.info(f"💰 Применена цена для: {chat_id}")
        except Exception as e:
            logger.error(f"❌ Ошибка price_apply: {e}")
            bot.answer_callback_query(call.id, text='❌ Ошибка')
    
    elif call.data == 'price_ignore':
        try:
            with open(RESPONSE_FILE, 'w', encoding='utf-8') as f:
                f.write('IGNORE_PRICE')
            bot.answer_callback_query(call.id, text='⚠️ Игнорируем')
            bot.edit_message_text("⚠️ Лог игнорируется", chat_id, call.message.message_id)
            logger.info(f"⏭️ Игнорирование для: {chat_id}")
        except Exception as e:
            logger.error(f"❌ Ошибка price_ignore: {e}")
            bot.answer_callback_query(call.id, text='❌ Ошибка')
    
    else:
        bot.answer_callback_query(call.id, text='❓ Неизвестная команда')

# ====================================================
# ФЛЕСК + MINI APP
# ====================================================

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', secrets.token_hex(16))
CORS(app)

if not os.path.exists('templates'):
    os.makedirs('templates')

def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        chat_id = request.headers.get('X-Chat-Id')
        password = request.headers.get('X-Password')
        if not chat_id or not password:
            return jsonify({'error': 'Unauthorized'}), 401
        db = load_db()
        if chat_id not in db:
            return jsonify({'error': 'User not found'}), 404
        if db[chat_id].get('password') != hash_password(password):
            return jsonify({'error': 'Invalid password'}), 401
        return f(chat_id=chat_id, *args, **kwargs)
    return decorated

# -------------------- СТРАНИЦЫ --------------------

@app.route('/app')
def mini_app():
    return render_template('index.html', base_url=BASE_URL)

@app.route('/agreement')
def agreement_page():
    return render_template('agreement.html')

@app.route('/privacy')
def privacy_page():
    return render_template('privacy.html')

@app.route('/health')
def health():
    return {"status": "ok", "service": "NEXUS AI"}, 200

@app.route('/')
def index():
    return {"status": "ok", "message": "NEXUS AI Bot is running"}

# -------------------- API РЕГИСТРАЦИЯ --------------------

@app.route('/api/register', methods=['POST'])
def register():
    data = request.get_json()
    chat_id = data.get('chat_id')
    password = data.get('password')
    
    if not chat_id or not password:
        return jsonify({'error': 'Chat ID and password required'}), 400
    
    valid, msg = validate_password(password)
    if not valid:
        return jsonify({'error': msg}), 400
    
    db = load_db()
    if chat_id not in db:
        return jsonify({'error': 'User not found. Start bot first.'}), 404
    
    if db[chat_id].get('password'):
        return jsonify({'error': 'Password already set. Please login.'}), 400
    
    db[chat_id]['password'] = hash_password(password)
    save_db(db)
    logger.info(f"📝 Пользователь зарегистрирован: {chat_id}")
    return jsonify({'success': True, 'message': 'Registration successful'})

@app.route('/api/login', methods=['POST'])
def login():
    data = request.get_json()
    chat_id = data.get('chat_id')
    password = data.get('password')
    
    if not chat_id or not password:
        return jsonify({'error': 'Chat ID and password required'}), 400
    
    db = load_db()
    if chat_id not in db:
        return jsonify({'error': 'User not found'}), 404
    
    if db[chat_id].get('password') != hash_password(password):
        return jsonify({'error': 'Invalid password'}), 401
    
    return jsonify({
        'success': True,
        'data': {
            'has_subscription': db[chat_id].get('subscription_end') is not None,
            'subscription_end': db[chat_id].get('subscription_end'),
            'platforms': db[chat_id].get('platforms', [])
        }
    })

# -------------------- API ПРОФИЛЬ --------------------

@app.route('/api/profile', methods=['GET'])
@require_auth
def get_profile(chat_id):
    db = load_db()
    user_data = db.get(chat_id, {})
    status, days = get_subscription_status(chat_id)
    
    return jsonify({
        'chat_id': chat_id,
        'platforms': user_data.get('platforms', []),
        'products': user_data.get('products', {}),
        'subscription_status': status,
        'subscription_days_left': days,
        'subscription_end': user_data.get('subscription_end'),
        'registration_date': user_data.get('registration_date'),
        'agreement_accepted': user_data.get('agreement_accepted', False),
        'auto_renew': user_data.get('auto_renew', False)
    })

# -------------------- API ТОВАРЫ --------------------

@app.route('/api/products', methods=['GET'])
@require_auth
def get_products(chat_id):
    db = load_db()
    products = db.get(chat_id, {}).get('products', {})
    result = {}
    
    for article, product in products.items():
        platform = product.get('platform', 'wildberries')
        current_price = product.get('price', 0)
        
        if platform == 'wildberries':
            info = get_product_info_wildberries(article)
        else:
            info = get_product_info_ozon(article, 
                db.get(chat_id, {}).get('ozon_client_id'),
                db.get(chat_id, {}).get('ozon_api_key'))
        
        if info:
            current_price = info.get('price', current_price)
        
        result[article] = {
            'name': product.get('name', 'Неизвестный товар'),
            'price': current_price,
            'platform': platform,
            'competitors': product.get('competitors', [])
        }
    
    return jsonify(result)

@app.route('/api/add_product', methods=['POST'])
@require_auth
def add_product(chat_id):
    data = request.get_json()
    article = data.get('article')
    platform = data.get('platform', 'wildberries')
    price = data.get('price')
    
    if not article or not validate_article(article):
        return jsonify({'error': 'Invalid article'}), 400
    
    db = load_db()
    if article in db[chat_id].get('products', {}):
        return jsonify({'error': 'Product already exists'}), 400
    
    if platform == 'ozon' and not db[chat_id].get('ozon_client_id'):
        return jsonify({'error': 'Ozon API keys required'}), 400
    
    if platform == 'wildberries':
        info = get_product_info_wildberries(article)
    else:
        info = get_product_info_ozon(article,
            db[chat_id].get('ozon_client_id'),
            db[chat_id].get('ozon_api_key'))
    
    name = info.get('name', 'Неизвестный товар') if info else 'Неизвестный товар'
    
    if 'products' not in db[chat_id]:
        db[chat_id]['products'] = {}
    
    db[chat_id]['products'][article] = {
        'name': name,
        'price': price or 0,
        'platform': platform,
        'competitors': []
    }
    
    if platform not in db[chat_id].get('platforms', []):
        db[chat_id]['platforms'].append(platform)
    
    if platform == 'ozon':
        db[chat_id]['ozon_client_id'] = data.get('ozon_client_id')
        db[chat_id]['ozon_api_key'] = data.get('ozon_api_key')
    
    save_db(db)
    logger.info(f"📦 Товар добавлен: {chat_id} -> {article}")
    return jsonify({'success': True, 'message': 'Product added', 'name': name})

@app.route('/api/add_competitor', methods=['POST'])
@require_auth
def add_competitor(chat_id):
    data = request.get_json()
    article = data.get('article')
    competitor = data.get('competitor')
    
    if not article or not competitor or not validate_article(competitor):
        return jsonify({'error': 'Invalid data'}), 400
    
    db = load_db()
    if article not in db[chat_id].get('products', {}):
        return jsonify({'error': 'Product not found'}), 404
    
    if competitor in db[chat_id]['products'][article].get('competitors', []):
        return jsonify({'error': 'Competitor already exists'}), 400
    
    db[chat_id]['products'][article]['competitors'].append(competitor)
    save_db(db)
    logger.info(f"👥 Конкурент добавлен: {chat_id} -> {article} -> {competitor}")
    return jsonify({'success': True, 'message': 'Competitor added'})

@app.route('/api/delete_product', methods=['POST'])
@require_auth
def delete_product(chat_id):
    data = request.get_json()
    article = data.get('article')
    
    if not article:
        return jsonify({'error': 'Article required'}), 400
    
    db = load_db()
    if article not in db[chat_id].get('products', {}):
        return jsonify({'error': 'Product not found'}), 404
    
    del db[chat_id]['products'][article]
    save_db(db)
    logger.info(f"🗑️ Товар удален: {chat_id} -> {article}")
    return jsonify({'success': True, 'message': 'Product deleted'})

# -------------------- API ПОДПИСКА --------------------

@app.route('/api/subscription/plans', methods=['GET'])
def get_plans():
    return jsonify(SUBSCRIPTION_PLANS)

@app.route('/api/subscription/status', methods=['GET'])
@require_auth
def get_subscription_info(chat_id):
    status, days = get_subscription_status(chat_id)
    db = load_db()
    return jsonify({
        'status': status,
        'days_left': days,
        'end_date': db.get(chat_id, {}).get('subscription_end'),
        'auto_renew': db.get(chat_id, {}).get('auto_renew', False)
    })

@app.route('/api/subscription/create_invoice', methods=['POST'])
@require_auth
def create_invoice(chat_id):
    data = request.get_json()
    plan_key = data.get('plan_key')
    
    if not plan_key or plan_key not in SUBSCRIPTION_PLANS:
        return jsonify({'error': 'Invalid plan'}), 400
    
    db = load_db()
    if not db[chat_id].get('agreement_accepted', False):
        return jsonify({'error': 'Please accept the agreement first'}), 400
    
    invoice_url = create_crypto_invoice(chat_id, plan_key)
    
    if invoice_url:
        return jsonify({'success': True, 'invoice_url': invoice_url})
    else:
        return jsonify({'error': 'Failed to create invoice'}), 500

@app.route('/api/agreement/accept', methods=['POST'])
@require_auth
def accept_agreement(chat_id):
    db = load_db()
    db[chat_id]['agreement_accepted'] = True
    save_db(db)
    return jsonify({'success': True, 'message': 'Agreement accepted'})

@app.route('/api/toggle_auto_renew', methods=['POST'])
@require_auth
def toggle_auto_renew(chat_id):
    db = load_db()
    current = db[chat_id].get('auto_renew', False)
    db[chat_id]['auto_renew'] = not current
    save_db(db)
    return jsonify({'success': True, 'auto_renew': db[chat_id]['auto_renew']})

# -------------------- API АНАЛИТИКА --------------------

@app.route('/api/analyze', methods=['GET'])
@require_auth
def analyze_prices(chat_id):
    article = request.args.get('article')
    db = load_db()
    
    if not article or article not in db[chat_id].get('products', {}):
        return jsonify({'error': 'Product not found'}), 404
    
    product = db[chat_id]['products'][article]
    platform = product.get('platform', 'wildberries')
    competitors = product.get('competitors', [])
    
    # Получаем текущие цены
    result = {
        'article': article,
        'name': product.get('name', 'Неизвестный товар'),
        'platform': platform,
        'my_price': 0,
        'competitors': []
    }
    
    if platform == 'wildberries':
        info = get_product_info_wildberries(article)
        if info:
            result['my_price'] = info.get('price', 0)
    else:
        info = get_product_info_ozon(article,
            db[chat_id].get('ozon_client_id'),
            db[chat_id].get('ozon_api_key'))
        if info:
            result['my_price'] = info.get('price', 0)
    
    for comp in competitors:
        if platform == 'wildberries':
            comp_info = get_product_info_wildberries(comp)
            if comp_info:
                result['competitors'].append({
                    'article': comp,
                    'price': comp_info.get('price', 0),
                    'name': comp_info.get('name', comp)
                })
        else:
            comp_info = get_product_info_ozon(comp,
                db[chat_id].get('ozon_client_id'),
                db[chat_id].get('ozon_api_key'))
            if comp_info:
                result['competitors'].append({
                    'article': comp,
                    'price': comp_info.get('price', 0),
                    'name': comp_info.get('name', comp)
                })
    
    return jsonify(result)

# -------------------- API РЕКЛАМА --------------------

@app.route('/api/advertisement', methods=['POST'])
def send_advertisement():
    data = request.get_json()
    chat_id = data.get('chat_id')
    ad_text = data.get('ad_text', "🔥 Специальное предложение! Продлите подписку со скидкой 20%!")
    
    if not chat_id:
        return jsonify({'error': 'chat_id required'}), 400
    
    try:
        bot.send_message(chat_id, ad_text, parse_mode="HTML")
        logger.info(f"📨 Реклама отправлена {chat_id}")
        return jsonify({'success': True, 'message': 'Advertisement sent'})
    except Exception as e:
        logger.error(f"❌ Ошибка рекламы: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/advertisement/broadcast', methods=['POST'])
def broadcast_advertisement():
    data = request.get_json()
    ad_text = data.get('ad_text', "🔥 NEXUS AI — защита маржинальности! Подписка со скидкой 20%!")
    
    db = load_db()
    sent_count = 0
    
    for chat_id in db.keys():
        try:
            bot.send_message(chat_id, ad_text, parse_mode="HTML")
            sent_count += 1
            time.sleep(0.5)  # Защита от бана
        except Exception as e:
            logger.error(f"❌ Ошибка рекламы для {chat_id}: {e}")
    
    logger.info(f"📨 Реклама отправлена {sent_count} пользователям")
    return jsonify({'success': True, 'sent': sent_count})

# ====================================================
# ЗАПУСК
# ====================================================

def run_flask():
    app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False)

if __name__ == "__main__":
    # Запускаем сканер цен
    scanner_thread = threading.Thread(target=scanner_loop, daemon=True)
    scanner_thread.start()
    logger.info("🔄 Сканер цен запущен")
    
    # Запускаем Flask
    logger.info(f"🚀 Запуск на порту {PORT}")
    logger.info(f"📱 Mini App доступен по адресу: {BASE_URL}/app")
    
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()
    
    # Запускаем бота
    try:
        bot.remove_webhook()
        logger.info("🤖 Бот запущен и готов к работе...")
        bot.polling(none_stop=True, interval=1, timeout=60, skip_pending=True)
    except Exception as e:
        logger.error(f"❌ Ошибка бота: {e}")
