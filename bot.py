import html
import json
import os
import re
import sqlite3
import traceback
from datetime import date, datetime, timezone
from pathlib import Path

import gspread
import pandas as pd
import telebot
from google.oauth2.service_account import Credentials
from telebot import types


# ============================================================
# НАСТРОЙКИ
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN")

FEEDBACK_CHAT_ID = -1002381508012
FEEDBACK_THREAD_ID = 10090

CSV_URL = (
    "https://docs.google.com/spreadsheets/d/"
    "1_ExJi6ZqZdzFPeMDTxEZBjAiNI0W6DFCAPGC90nK4Bk/"
    "export?format=csv&gid=949169408"
)

GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "").strip()
GOOGLE_SHEET_TAB = os.getenv("GOOGLE_SHEET_TAB", "Заявки").strip() or "Заявки"
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "").strip()

VASILISA_BOT_URL = os.getenv(
    "VASILISA_BOT_URL",
    "https://t.me/pzk_vasilisa_bot",
)
FREE120_RULES_URL = os.getenv(
    "FREE120_RULES_URL",
    "https://www.free120pzk.com/rules",
)

SHEET_HEADERS = [
    "Дата отправки (UTC)",
    "ФИО ПЗК",
    "Дата рождения",
    "Ссылка на Мемориал",
    "Состояние здоровья",
    "Необходима финансовая поддержка",
    "Ознакомление с правилами #FREE120",
    "Контакт для обратной связи",
    "Telegram user_id",
]

DATA_DIR = Path(os.getenv("DATA_DIR", "."))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "bot_messages.sqlite3"

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

bot = telebot.TeleBot(BOT_TOKEN)


# ============================================================
# КНОПКИ МЕНЮ
# ============================================================

BTN_STORIES = "🎨 Смотреть истории"
BTN_SEARCH = "🔎 Найти человека"
BTN_BIRTHDAYS = "🎂 Ближайшие дни рождения"
BTN_DONATE = "❤️ Поддержать кампанию"
BTN_FORM = "📝 Запрос финансовой помощи"

MENU_BUTTONS = {
    BTN_STORIES,
    BTN_SEARCH,
    BTN_BIRTHDAYS,
    BTN_DONATE,
    BTN_FORM,
}


def make_main_menu():
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
    markup.row(BTN_STORIES)
    markup.row(BTN_SEARCH, BTN_BIRTHDAYS)
    markup.row(BTN_FORM)
    markup.row(BTN_DONATE)
    return markup


def show_main_menu(chat_id, text="Выберите действие или напишите сообщение команде:"):
    bot.send_message(chat_id, text, reply_markup=make_main_menu())


# ============================================================
# БАЗА ДАННЫХ: СВЯЗЬ СООБЩЕНИЙ И СОСТОЯНИЕ АНКЕТЫ
# ============================================================

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS forwarded_messages (
                group_message_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS form_sessions (
                user_id INTEGER PRIMARY KEY,
                step TEXT NOT NULL,
                data_json TEXT NOT NULL
            )
            """
        )
        conn.commit()


def save_message_mapping(group_message_id, user_id):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO forwarded_messages
            (group_message_id, user_id)
            VALUES (?, ?)
            """,
            (group_message_id, user_id),
        )
        conn.commit()


def get_user_for_group_message(group_message_id):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT user_id
            FROM forwarded_messages
            WHERE group_message_id = ?
            """,
            (group_message_id,),
        ).fetchone()

    return row[0] if row else None


def save_form_session(user_id, step, data):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO form_sessions
            (user_id, step, data_json)
            VALUES (?, ?, ?)
            """,
            (user_id, step, json.dumps(data, ensure_ascii=False)),
        )
        conn.commit()


def get_form_session(user_id):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT step, data_json
            FROM form_sessions
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

    if not row:
        return None
    return row[0], json.loads(row[1])


def clear_form_session(user_id):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "DELETE FROM form_sessions WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()


init_db()


# ============================================================
# ЗАПИСЬ АНКЕТЫ В GOOGLE ТАБЛИЦУ
# ============================================================

def extract_sheet_id(raw_value):
    match = re.search(r"/d/([a-zA-Z0-9-_]+)", raw_value)
    if match:
        return match.group(1)
    return raw_value.strip()


def get_sheets_worksheet():
    sheet_id = extract_sheet_id(GOOGLE_SHEET_ID)
    if not sheet_id:
        raise RuntimeError("Не задана переменная окружения GOOGLE_SHEET_ID")

    scopes = ["https://www.googleapis.com/auth/spreadsheets"]

    if GOOGLE_CREDENTIALS_JSON:
        creds_info = json.loads(GOOGLE_CREDENTIALS_JSON, strict=False)
        if "private_key" in creds_info:
            creds_info["private_key"] = creds_info["private_key"].replace("\\n", "\n")
        credentials = Credentials.from_service_account_info(
            creds_info,
            scopes=scopes,
        )
    elif GOOGLE_CREDENTIALS_FILE:
        credentials = Credentials.from_service_account_file(
            GOOGLE_CREDENTIALS_FILE,
            scopes=scopes,
        )
    else:
        raise RuntimeError(
            "Задайте GOOGLE_CREDENTIALS_JSON или GOOGLE_CREDENTIALS_FILE"
        )

    client = gspread.authorize(credentials)
    spreadsheet = client.open_by_key(sheet_id)

    try:
        worksheet = spreadsheet.worksheet(GOOGLE_SHEET_TAB)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(
            title=GOOGLE_SHEET_TAB,
            rows=1000,
            cols=len(SHEET_HEADERS),
        )

    first_row = worksheet.row_values(1)
    if not first_row:
        worksheet.append_row(SHEET_HEADERS, value_input_option="USER_ENTERED")

    return worksheet


def append_form_to_sheet(user_id, data):
    worksheet = get_sheets_worksheet()
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    row = [
        timestamp,
        data.get("full_name", ""),
        data.get("birth_date", ""),
        data.get("memorial_url", ""),
        data.get("health", ""),
        data.get("financial_support", ""),
        data.get("rules_confirmed", ""),
        data.get("contact", ""),
        str(user_id),
    ]
    worksheet.append_row(row, value_input_option="USER_ENTERED")


# ============================================================
# ОБЩИЕ ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

def escape_html(value):
    if value is None:
        return ""
    return html.escape(str(value))


def has_value(value):
    return pd.notna(value) and str(value).strip() not in ("", "nan", "None")


def load_people():
    df = pd.read_csv(CSV_URL, encoding="utf-8-sig")

    if "published" in df.columns:
        df["published"] = df["published"].astype(str).str.lower()
        df = df[df["published"] == "true"]

    if "id" in df.columns:
        df["id"] = df["id"].astype(str)

    return df


def get_person(df, person_id):
    matches = df[df["id"] == str(person_id)]
    if matches.empty:
        return None
    return matches.iloc[0]


# ============================================================
# АНКЕТА (/form и кнопка меню)
# ============================================================

BTN_FORM_CANCEL = "❌ Отменить анкету"
BTN_NO_MEMORIAL = "Нет страницы в Мемориале"
BTN_SUPPORT_YES = "Да"
BTN_SUPPORT_NO = "Нет"
BTN_RULES_OK = "✅ Подтверждаю, с правилами ознакомлен(а)"
BTN_USE_TG_CONTACT = "Сохранить мой контакт Telegram"


def make_form_keyboard(*rows):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for row in rows:
        markup.row(*row)
    markup.row(BTN_FORM_CANCEL)
    return markup


def format_telegram_contact(user):
    parts = []
    if user.username:
        parts.append(f"@{user.username}")
    full = " ".join(p for p in (user.first_name, user.last_name) if p)
    if full:
        parts.append(full)
    parts.append(f"id:{user.id}")
    return " | ".join(parts)


def ask_birth_date(chat_id):
    bot.send_message(
        chat_id,
        "2/7. Укажите дату рождения в формате ДД.ММ.ГГГГ (например, 14.05.1989):",
        reply_markup=make_form_keyboard(),
    )


def ask_memorial_url(chat_id):
    bot.send_message(
        chat_id,
        "3/7. Пришлите ссылку на страницу в Мемориале.\n\n"
        "Если страницы нет, нажмите кнопку ниже — мы подскажем, "
        "как подать данные в бот Василиса (@pzk_vasilisa_bot), и продолжим анкету.",
        reply_markup=make_form_keyboard([BTN_NO_MEMORIAL]),
    )


def ask_health(chat_id):
    bot.send_message(
        chat_id,
        "4/7. Опишите состояние здоровья одним абзацем:",
        reply_markup=make_form_keyboard(),
    )


def ask_financial_support(chat_id):
    bot.send_message(
        chat_id,
        "5/7. Необходима ли финансовая поддержка?",
        reply_markup=make_form_keyboard([BTN_SUPPORT_YES, BTN_SUPPORT_NO]),
    )


def ask_rules_confirmation(chat_id):
    bot.send_message(
        chat_id,
        "6/7. Подтвердите, что ознакомились с правилами оказания "
        f"финансовой помощи кампанией #FREE120:\n{FREE120_RULES_URL}",
        reply_markup=make_form_keyboard([BTN_RULES_OK]),
        disable_web_page_preview=True,
    )


def ask_contact(chat_id):
    bot.send_message(
        chat_id,
        "7/7. Укажите контакт для обратной связи текстом "
        "или нажмите кнопку, чтобы сохранить ваш контакт Telegram:",
        reply_markup=make_form_keyboard([BTN_USE_TG_CONTACT]),
    )


@bot.message_handler(
    commands=["form"],
    func=lambda message: message.chat.type == "private",
)
@bot.message_handler(
    func=lambda message: message.chat.type == "private"
    and message.text == BTN_FORM
)
def start_form(message):
    waiting_for_search.pop(message.from_user.id, None)
    save_form_session(message.from_user.id, "full_name", {})
    bot.send_message(
        message.chat.id,
        "Заполняем анкету на финансовую помощь (7 шагов). В любой момент можно нажать «❌ Отменить анкету».\n\n"
        "1/7. Укажите ФИО ПЗК:",
        reply_markup=make_form_keyboard(),
    )


@bot.message_handler(
    commands=["cancel"],
    func=lambda message: message.chat.type == "private",
)
def cancel_form_command(message):
    if get_form_session(message.from_user.id):
        clear_form_session(message.from_user.id)
        show_main_menu(message.chat.id, "Заполнение анкеты отменено.")
    else:
        show_main_menu(message.chat.id, "Активной анкеты сейчас нет.")


def handle_form_step(message, step, data):
    user_id = message.from_user.id
    chat_id = message.chat.id
    text = (message.text or "").strip()

    if text == BTN_FORM_CANCEL:
        clear_form_session(user_id)
        show_main_menu(chat_id, "Заполнение анкеты отменено.")
        return

    if step == "full_name":
        if not text:
            bot.send_message(
                chat_id,
                "Введите ФИО ПЗК текстом.",
                reply_markup=make_form_keyboard(),
            )
            return
        data["full_name"] = text
        save_form_session(user_id, "birth_date", data)
        ask_birth_date(chat_id)
        return

    if step == "birth_date":
        try:
            parsed = datetime.strptime(text, "%d.%m.%Y").date()
            if parsed > date.today() or parsed.year < 1900:
                raise ValueError("out of range")
        except ValueError:
            bot.send_message(
                chat_id,
                "Пожалуйста, введите корректную дату в формате ДД.ММ.ГГГГ (например, 14.05.1989).",
                reply_markup=make_form_keyboard(),
            )
            return
        data["birth_date"] = parsed.strftime("%d.%m.%Y")
        save_form_session(user_id, "memorial_url", data)
        ask_memorial_url(chat_id)
        return

    if step == "memorial_url":
        if text == BTN_NO_MEMORIAL:
            data["memorial_url"] = "Нет страницы (направлен в @pzk_vasilisa_bot)"
            save_form_session(user_id, "health", data)
            bot.send_message(
                chat_id,
                "Пожалуйста, подайте данные в бот Василиса (@pzk_vasilisa_bot): "
                f"{VASILISA_BOT_URL}\n\n"
                "А пока продолжим заполнение этой анкеты.",
                disable_web_page_preview=True,
            )
            ask_health(chat_id)
            return

        if not re.match(r"^https?://\S+$", text):
            bot.send_message(
                chat_id,
                "Пришлите ссылку, начинающуюся с http:// или https://, "
                "либо нажмите «Нет страницы в Мемориале».",
                reply_markup=make_form_keyboard([BTN_NO_MEMORIAL]),
            )
            return

        data["memorial_url"] = text
        save_form_session(user_id, "health", data)
        ask_health(chat_id)
        return

    if step == "health":
        if not text:
            bot.send_message(
                chat_id,
                "Опишите состояние здоровья текстовым сообщением (одним абзацем).",
                reply_markup=make_form_keyboard(),
            )
            return
        one_paragraph = re.sub(r"\s+", " ", text).strip()
        data["health"] = one_paragraph
        save_form_session(user_id, "financial_support", data)
        ask_financial_support(chat_id)
        return

    if step == "financial_support":
        if text not in (BTN_SUPPORT_YES, BTN_SUPPORT_NO):
            bot.send_message(
                chat_id,
                "Выберите вариант кнопкой: «Да» или «Нет».",
                reply_markup=make_form_keyboard([BTN_SUPPORT_YES, BTN_SUPPORT_NO]),
            )
            return
        data["financial_support"] = text
        save_form_session(user_id, "rules_confirmed", data)
        ask_rules_confirmation(chat_id)
        return

    if step == "rules_confirmed":
        if text != BTN_RULES_OK:
            bot.send_message(
                chat_id,
                "Чтобы продолжить, подтвердите ознакомление с правилами кнопкой ниже:\n"
                f"{FREE120_RULES_URL}",
                reply_markup=make_form_keyboard([BTN_RULES_OK]),
                disable_web_page_preview=True,
            )
            return
        data["rules_confirmed"] = "Да"
        save_form_session(user_id, "contact", data)
        ask_contact(chat_id)
        return

    if step == "contact":
        if text == BTN_USE_TG_CONTACT:
            contact_value = format_telegram_contact(message.from_user)
        elif message.contact and message.contact.phone_number:
            contact_value = message.contact.phone_number
        elif text:
            contact_value = text
        else:
            bot.send_message(
                chat_id,
                "Введите контакт текстом или нажмите кнопку «Сохранить мой контакт Telegram».",
                reply_markup=make_form_keyboard([BTN_USE_TG_CONTACT]),
            )
            return

        data["contact"] = contact_value

        try:
            append_form_to_sheet(user_id, data)
        except Exception as error:
            print(f"Ошибка записи анкеты в Google Таблицу: {type(error).__name__}: {error}")
            traceback.print_exc()
            save_form_session(user_id, "contact", data)
            bot.send_message(
                chat_id,
                "Не удалось сохранить анкету в таблицу из-за технической ошибки. "
                "Попробуйте ещё раз нажать кнопку или отправить контакт чуть позже.",
                reply_markup=make_form_keyboard([BTN_USE_TG_CONTACT]),
            )
            return

        clear_form_session(user_id)
        show_main_menu(chat_id, "Спасибо! Анкета сохранена.")


# ============================================================
# КАРТОЧКИ ЛЮДЕЙ
# ============================================================

def build_short_card(person, max_len=1024):
    text_blocks = []

    if has_value(person.get("artist")):
        text_blocks.append(
            f"<i>Художник: {escape_html(person['artist'])}</i>"
        )

    if has_value(person.get("short_name")):
        text_blocks.append(f"<b>{escape_html(person['short_name'])}</b>")

    if has_value(person.get("status")):
        text_blocks.append(escape_html(person["status"]))

    if has_value(person.get("persecution_articles_criminal_code_ru")):
        text_blocks.append(
            "Статья: "
            + escape_html(person["persecution_articles_criminal_code_ru"])
        )

    if has_value(person.get("verdict_essence_ru")):
        text_blocks.append(
            "Вердикт: " + escape_html(person["verdict_essence_ru"])
        )

    if has_value(person.get("persecution_case_profile_ru")):
        text_blocks.append(
            escape_html(person["persecution_case_profile_ru"])
        )

    text = "\n\n".join(text_blocks)
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."

    person_id = str(person["id"])

    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton(
            "Читать подробнее",
            callback_data=f"full_{person_id}",
        )
    )
    markup.add(
        types.InlineKeyboardButton(
            "Другой человек",
            callback_data="random",
        )
    )
    markup.add(
        types.InlineKeyboardButton(
            "❤️ Поддержать кампанию",
            url="https://www.free120pzk.com/donate",
        )
    )

    image_url = str(person.get("image", "")).strip()
    if image_url.lower() in ("", "nan", "none"):
        image_url = None

    return image_url, text, markup


def send_short_card(chat_id, person):
    image_url, text, markup = build_short_card(person)

    if image_url:
        try:
            bot.send_photo(
                chat_id,
                image_url,
                caption=text or None,
                reply_markup=markup,
                parse_mode="HTML",
            )
            return
        except Exception as error:
            print(f"Не удалось отправить фото карточки: {error}")

    bot.send_message(
        chat_id,
        text or "Для этой карточки пока нет описания.",
        reply_markup=markup,
        parse_mode="HTML",
    )


def build_full_card(person):
    blocks = []

    if has_value(person.get("name")):
        blocks.append(f"<b>{escape_html(person['name'])}</b>")

    fields = [
        ("Дата рождения", "birth_year"),
        ("Статус", "status"),
        ("Где находится", "place"),
        ("История", "story"),
    ]

    for title, field in fields:
        if has_value(person.get(field)):
            blocks.append(
                f"<b>{escape_html(title)}</b>\n"
                f"{escape_html(person[field])}"
            )

    text = "\n\n".join(blocks)

    if len(text) > 4096:
        text = text[:4090] + "..."

    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton(
            "⬅️ Назад",
            callback_data=f"short_{person['id']}",
        )
    )
    markup.add(
        types.InlineKeyboardButton(
            "Другой человек",
            callback_data="random",
        )
    )

    return text, markup


# ============================================================
# /START
# ============================================================

@bot.message_handler(commands=["start"])
def send_welcome(message):
    waiting_for_search.pop(message.from_user.id, None)
    clear_form_session(message.from_user.id)
    show_main_menu(message.chat.id)


# ============================================================
# ОСНОВНЫЕ КНОПКИ
# ============================================================

@bot.message_handler(
    func=lambda message: message.chat.type == "private"
    and message.text == BTN_STORIES
)
def random_story(message):
    waiting_for_search.pop(message.from_user.id, None)
    clear_form_session(message.from_user.id)
    try:
        df = load_people()

        if df.empty:
            bot.send_message(
                message.chat.id,
                "В базе пока нет опубликованных историй.",
            )
            return

        person = df.sample(1).iloc[0]
        send_short_card(message.chat.id, person)

    except Exception as error:
        print(f"Ошибка при загрузке случайной истории: {error}")
        bot.send_message(
            message.chat.id,
            "Не удалось загрузить историю. Попробуйте позже.",
        )


@bot.message_handler(
    func=lambda message: message.chat.type == "private"
    and message.text == BTN_SEARCH
)
def ask_name(message):
    clear_form_session(message.from_user.id)
    bot.send_message(
        message.chat.id,
        "Введите имя или фамилию для поиска. "
        "Чтобы отменить поиск, нажмите одну из кнопок меню.",
    )
    waiting_for_search[message.from_user.id] = True


@bot.message_handler(
    func=lambda message: message.chat.type == "private"
    and message.text == BTN_BIRTHDAYS
)
def birthdays(message):
    waiting_for_search.pop(message.from_user.id, None)
    clear_form_session(message.from_user.id)
    try:
        df = load_people()

        if "birth_year" not in df.columns:
            bot.send_message(
                message.chat.id,
                "В таблице нет поля birth_year.",
            )
            return

        today = date.today()
        upcoming = []

        for _, person in df.iterrows():
            raw = str(person.get("birth_year", "")).strip()

            if not raw or raw.lower() in ("nan", "none"):
                continue

            try:
                _, month, day = raw[:10].split("-")
                month = int(month)
                day = int(day)
                birthday = date(today.year, month, day)
            except (ValueError, TypeError):
                continue

            if birthday < today:
                try:
                    birthday = date(today.year + 1, month, day)
                except ValueError:
                    continue

            days_left = (birthday - today).days

            if days_left <= 7:
                upcoming.append((days_left, person, f"{day:02d}.{month:02d}"))

        if not upcoming:
            bot.send_message(
                message.chat.id,
                "В ближайшие 7 дней дней рождений нет.",
            )
            return

        upcoming.sort(key=lambda item: item[0])

        markup = types.InlineKeyboardMarkup()
        text_lines = ["🎂 Ближайшие дни рождения:\n"]

        for days_left, person, human_date in upcoming:
            name = str(person.get("short_name", "")).strip()
            person_id = str(person.get("id"))

            if not name or name.lower() == "nan":
                name = str(person.get("name", "Без имени"))

            text_lines.append(
                f"{escape_html(name)} — {human_date} "
                f"(через {days_left} дн.)"
            )

            markup.add(
                types.InlineKeyboardButton(
                    text=f"{name[:45]} ({days_left} дн.)",
                    callback_data=f"short_{person_id}",
                )
            )

        bot.send_message(
            message.chat.id,
            "\n".join(text_lines),
            reply_markup=markup,
            parse_mode="HTML",
        )

    except Exception as error:
        print(f"Ошибка при загрузке дней рождения: {error}")
        bot.send_message(
            message.chat.id,
            "Не удалось загрузить дни рождения. Попробуйте позже.",
        )


@bot.message_handler(
    func=lambda message: message.chat.type == "private"
    and message.text == BTN_DONATE
)
def donation(message):
    waiting_for_search.pop(message.from_user.id, None)
    clear_form_session(message.from_user.id)
    bot.send_message(
        message.chat.id,
        "Кампания #free120 собирает средства для помощи "
        "политзаключённым по заявкам доверенных лиц:\n"
        "— передачи\n"
        "— лекарства\n"
        "— адвокаты\n"
        "— дорога родственникам\n\n"
        "Поддержать: https://www.free120pzk.com/donate",
        disable_web_page_preview=True,
    )


# ============================================================
# CALLBACK-КНОПКИ В КАРТОЧКАХ
# ============================================================

@bot.callback_query_handler(func=lambda call: True)
def callback_inline(call):
    try:
        if call.data == "random":
            df = load_people()

            if df.empty:
                bot.send_message(
                    call.message.chat.id,
                    "В базе пока нет опубликованных историй.",
                )
            else:
                person = df.sample(1).iloc[0]
                send_short_card(call.message.chat.id, person)

            bot.answer_callback_query(call.id)
            return

        if call.data.startswith("short_"):
            person_id = call.data[len("short_"):]
            df = load_people()
            person = get_person(df, person_id)

            if person is None:
                bot.answer_callback_query(
                    call.id,
                    "Человек не найден.",
                    show_alert=True,
                )
                return

            send_short_card(call.message.chat.id, person)
            bot.answer_callback_query(call.id)
            return

        if call.data.startswith("full_"):
            person_id = call.data[len("full_"):]
            df = load_people()
            person = get_person(df, person_id)

            if person is None:
                bot.answer_callback_query(
                    call.id,
                    "Человек не найден.",
                    show_alert=True,
                )
                return

            text, markup = build_full_card(person)
            bot.send_message(
                call.message.chat.id,
                text or "Подробная информация пока отсутствует.",
                reply_markup=markup,
                parse_mode="HTML",
            )
            bot.answer_callback_query(call.id)
            return

        bot.answer_callback_query(call.id)

    except Exception as error:
        print(f"Ошибка callback: {error}")
        bot.answer_callback_query(
            call.id,
            "Не удалось выполнить действие.",
            show_alert=True,
        )


# ============================================================
# ПОИСК
# ============================================================

waiting_for_search = {}


def search_people(message):
    query = (message.text or "").strip().lower()

    if not query:
        bot.send_message(
            message.chat.id,
            "Введите имя или фамилию текстом.",
        )
        return

    try:
        df = load_people()

        if "name" not in df.columns or "short_name" not in df.columns:
            bot.send_message(
                message.chat.id,
                "В таблице отсутствуют необходимые поля для поиска.",
            )
            return

        name_matches = df["name"].fillna("").astype(str).str.lower().str.contains(
            query, regex=False
        )
        short_matches = df["short_name"].fillna("").astype(str).str.lower().str.contains(
            query, regex=False
        )
        results = df[name_matches | short_matches]

        if results.empty:
            bot.send_message(message.chat.id, "Совпадений не найдено.")
            return

        markup = types.InlineKeyboardMarkup()

        for _, person in results.head(50).iterrows():
            label = str(person.get("short_name", "")).strip()

            if not label or label.lower() == "nan":
                label = str(person.get("name", "Без имени"))

            markup.add(
                types.InlineKeyboardButton(
                    label[:60],
                    callback_data=f"short_{person['id']}",
                )
            )

        suffix = ""
        if len(results) > 50:
            suffix = "\nПоказаны первые 50 результатов."

        bot.send_message(
            message.chat.id,
            f"Найдено {len(results)}:{suffix}",
            reply_markup=markup,
        )

    except Exception as error:
        print(f"Ошибка поиска: {error}")
        bot.send_message(
            message.chat.id,
            "Не удалось выполнить поиск. Попробуйте позже.",
        )


# ============================================================
# ПЕРЕСЫЛКА ЛЮБЫХ СООБЩЕНИЙ ПОЛЬЗОВАТЕЛЯ КОМАНДЕ
# ============================================================

def forward_user_message_to_team(message):
    user = message.from_user

    try:
        forwarded = bot.forward_message(
            chat_id=FEEDBACK_CHAT_ID,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
            message_thread_id=FEEDBACK_THREAD_ID,
        )

        save_message_mapping(forwarded.message_id, user.id)

        bot.send_message(
            message.chat.id,
            "Сообщение отправлено команде.",
            reply_markup=make_main_menu(),
        )

    except Exception as error:
        print(f"Ошибка пересылки сообщения от пользователя {user.id}: {error}")
        bot.send_message(
            message.chat.id,
            "Не удалось отправить сообщение команде. "
            "Попробуйте ещё раз позже.",
            reply_markup=make_main_menu(),
        )


# ============================================================
# ОТВЕТЫ КОМАНДЫ ПОЛЬЗОВАТЕЛЮ
# ============================================================

@bot.message_handler(
    content_types=[
        "text",
        "photo",
        "document",
        "video",
        "audio",
        "voice",
        "video_note",
        "animation",
        "sticker",
        "location",
        "contact",
        "venue",
        "poll",
    ],
    func=lambda message: (
        message.chat.id == FEEDBACK_CHAT_ID
        and message.reply_to_message is not None
        and message.from_user is not None
        and not message.from_user.is_bot
    ),
)
def reply_from_team(message):
    print(
        f"[TEAM REPLY] type={message.content_type}, "
        f"message_id={message.message_id}, "
        f"reply_to={message.reply_to_message.message_id}"
    )
    replied_message_id = message.reply_to_message.message_id
    user_id = get_user_for_group_message(replied_message_id)

    if user_id is None:
        original_text = (
            message.reply_to_message.text
            or message.reply_to_message.caption
            or ""
        )

        match = re.search(r"\(id:\s*(\d+)\)", original_text)

        if match:
            user_id = int(match.group(1))

    if user_id is None:
        return

    try:
        bot.forward_message(
            chat_id=user_id,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
        )

    except Exception as error:
        print(f"Не удалось отправить ответ пользователю {user_id}: {error}")
        bot.send_message(
            message.chat.id,
            f"Не удалось доставить ответ пользователю {user_id}: {error}",
            message_thread_id=FEEDBACK_THREAD_ID,
        )


# ============================================================
# УНИВЕРСАЛЬНЫЙ ОБРАБОТЧИК
# ============================================================

@bot.message_handler(
    content_types=[
        "text",
        "photo",
        "document",
        "video",
        "audio",
        "voice",
        "video_note",
        "animation",
        "sticker",
        "location",
        "contact",
        "venue",
        "poll",
    ],
    func=lambda message: message.chat.type == "private",
)
def handle_other_messages(message):
    user_id = message.from_user.id

    form_session = get_form_session(user_id)
    if form_session is not None:
        step, data = form_session
        handle_form_step(message, step, data)
        return

    if waiting_for_search.get(user_id):
        if message.text in MENU_BUTTONS:
            waiting_for_search.pop(user_id, None)
            return

        if message.text and not message.text.startswith("/"):
            waiting_for_search.pop(user_id, None)
            search_people(message)
            return

        bot.send_message(
            message.chat.id,
            "Для поиска введите имя или фамилию текстом. "
            "Либо выберите другую команду в меню.",
            reply_markup=make_main_menu(),
        )
        return

    forward_user_message_to_team(message)


# ============================================================
# ЗАПУСК
# ============================================================

if __name__ == "__main__":
    try:
        bot.set_my_commands(
            [
                types.BotCommand("start", "Открыть главное меню"),
                types.BotCommand("form", "Заполнить анкету"),
                types.BotCommand("cancel", "Отменить заполнение анкеты"),
            ]
        )
    except Exception as error:
        print(f"Не удалось зарегистрировать команды меню: {error}")

    print("Bot is running...")
    bot.infinity_polling(
        skip_pending=True,
        timeout=30,
        long_polling_timeout=30,
    )
