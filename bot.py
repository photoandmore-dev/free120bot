import html
import os
import sqlite3
from datetime import date
from pathlib import Path

import pandas as pd
import telebot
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

# На Railway лучше подключить Volume и указать путь к нему
# через переменную DATA_DIR. Тогда соответствие сообщений
# пользователям сохранится после перезапуска бота.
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

MENU_BUTTONS = {
    BTN_STORIES,
    BTN_SEARCH,
    BTN_BIRTHDAYS,
    BTN_DONATE,
}


def make_main_menu():
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
    markup.row(BTN_STORIES)
    markup.row(BTN_SEARCH, BTN_BIRTHDAYS)
    markup.row(BTN_DONATE)
    return markup


def show_main_menu(chat_id, text="Выберите действие или напишите сообщение команде:"):
    bot.send_message(chat_id, text, reply_markup=make_main_menu())


# ============================================================
# БАЗА ДАННЫХ: СВЯЗЬ СООБЩЕНИЙ В ГРУППЕ С ПОЛЬЗОВАТЕЛЯМИ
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


init_db()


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
    show_main_menu(message.chat.id)


# ============================================================
# ОСНОВНЫЕ КНОПКИ
# ============================================================

@bot.message_handler(func=lambda message: message.chat.type == "private"
                     and message.text == BTN_STORIES)
def random_story(message):
    waiting_for_search.pop(message.from_user.id, None)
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


@bot.message_handler(func=lambda message: message.chat.type == "private"
                     and message.text == BTN_SEARCH)
def ask_name(message):
    bot.send_message(
        message.chat.id,
        "Введите имя или фамилию для поиска. "
        "Чтобы отменить поиск, нажмите одну из кнопок меню.",
    )
    # Состояние хранится в памяти. После перезапуска бота
    # пользователь просто сможет начать поиск заново.
    waiting_for_search[message.from_user.id] = True


@bot.message_handler(func=lambda message: message.chat.type == "private"
                     and message.text == BTN_BIRTHDAYS)
def birthdays(message):
    waiting_for_search.pop(message.from_user.id, None)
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
                    # Например, 29 февраля в невисокосном году.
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


@bot.message_handler(func=lambda message: message.chat.type == "private"
                     and message.text == BTN_DONATE)
def donation(message):
    waiting_for_search.pop(message.from_user.id, None)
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

        # Ограничиваем число кнопок, чтобы не создавать слишком
        # большую клавиатуру Telegram.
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
        # forward_message сохраняет пересылку от имени исходного
        # пользователя. Команда видит, кто именно написал сообщение.
        forwarded = bot.forward_message(
            chat_id=FEEDBACK_CHAT_ID,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
            message_thread_id=FEEDBACK_THREAD_ID,
        )

        # Запоминаем соответствие именно ID пересланного сообщения,
        # чтобы команда могла ответить на него через Reply.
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
        # Совместимость со старыми текстовыми сообщениями,
        # в которых ID пользователя был записан в тексте.
        original_text = (
            message.reply_to_message.text
            or message.reply_to_message.caption
            or ""
        )

        import re
        match = re.search(r"\(id:\s*(\d+)\)", original_text)

        if match:
            user_id = int(match.group(1))

    if user_id is None:
        return

    try:
        # Пересылаем ответ команды любого поддерживаемого типа:
        # текст, фото, документ, видео, голосовое и т. д.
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

    # Если пользователь находится в процессе поиска, сначала
    # воспринимаем следующее текстовое сообщение как поисковый запрос.
    if waiting_for_search.get(user_id):
        if message.text in MENU_BUTTONS:
            waiting_for_search.pop(user_id, None)
            # Нажатия кнопок меню обрабатываются отдельными
            # обработчиками выше. Здесь ничего делать не нужно.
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

    # Все остальные сообщения, не совпавшие с кнопками меню,
    # считаются обращением к команде.
    forward_user_message_to_team(message)


# ============================================================
# ЗАПУСК
# ============================================================

if __name__ == "__main__":
    print("Bot is running...")
    bot.infinity_polling(
        skip_pending=True,
        timeout=30,
        long_polling_timeout=30,
    )
