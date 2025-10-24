import asyncio
import logging
import random
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app import bot
from data import config
from db.database import db
from keyboards.reply.keyboards import create_balance_keyboard
from lang.translate import get_translation, get_user_language
from utils.generate_key import rand_string


logger = logging.getLogger(__name__)


def escape_markdown_v2(text: str) -> str:
    """Escape Telegram MarkdownV2 meta characters in ``text``."""

    return re.sub(r"([_*\\[\\]()~`>#+\-=|{}.!])", r"\\\\\\1", text)


MEDIA_ROOT = Path(getattr(config, "MEDIA_ROOT", "/root/quizbot")).expanduser()

if not MEDIA_ROOT.is_absolute():
    MEDIA_ROOT = (Path.cwd() / MEDIA_ROOT).resolve()

try:
    MEDIA_ROOT = MEDIA_ROOT.resolve(strict=False)
except (OSError, RuntimeError):
    logger.debug("Unable to resolve MEDIA_ROOT strictly", exc_info=True)


@dataclass(slots=True)
class BannerData:
    """Prepared banner payload for quiz announcements."""

    text: str
    markup: InlineKeyboardMarkup
    media: Optional[FSInputFile]


def _resolve_media_file(relative_path: Optional[str]) -> Optional[FSInputFile]:
    """Return a safely resolved :class:`FSInputFile` for ``relative_path`` if it exists."""

    if not relative_path:
        return None

    candidate = (MEDIA_ROOT / relative_path).expanduser()

    try:
        candidate = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        logger.warning("Failed to resolve media path: %s", candidate)
        return None

    try:
        candidate.relative_to(MEDIA_ROOT)
    except ValueError:
        logger.warning("Rejected media path outside MEDIA_ROOT: %s", candidate)
        return None

    if not candidate.exists():
        logger.warning("Media file does not exist: %s", candidate)
        return None

    return FSInputFile(candidate)


async def _prepare_test_banner(user_id: int, test_uid: str, callback_prefix: str) -> tuple[int, Optional[BannerData], Optional[str]]:
    """Gather banner data for the given ``test_uid``.

    Returns a tuple ``(lang, banner, error_message)``.
    """

    lang = await get_user_language(user_id)

    test_info = await db.fetchone(
        """
        SELECT title, test_uid, description, banner_url, prize, status
        FROM tests WHERE test_uid = %s
        """,
        (test_uid,),
    )

    if not test_info:
        return lang, None, get_translation(lang, "quiz_notfound")

    if test_info["status"] == 0:
        return lang, None, get_translation(lang, "test_not_active")

    question_count_row = await db.fetchone(
        """
        SELECT COUNT(*) AS total_questions FROM questions WHERE test_uid = %s
        """,
        (test_uid,),
    )
    question_count = question_count_row["total_questions"] if question_count_row else 0

    if test_info["prize"]:
        prize_text = f"🏆 <b>{get_translation(lang, 'prize')}</b>: {test_info['prize']} XTR"
    else:
        prize_text = f"🏆 <b>{get_translation(lang, 'prize')}</b>: {get_translation(lang, 'no')}"

    winner = await db.fetchone(
        """
        SELECT users.user_id, users.fname, users.lname, users.username
        FROM test_results
        JOIN users ON test_results.user_id = users.user_id
        WHERE test_results.test_uid = %s AND test_results.is_winner = 1
        """,
        (test_uid,),
    )

    if winner:
        username = winner["username"] or winner["user_id"]
        winner_text = (
            f"🎖 <b>{get_translation(lang, 'winner')}</b>: {winner['fname']} {winner['lname']} (@{username})"
        )
    else:
        winner_text = f"🎖 <b>{get_translation(lang, 'winner')}</b>: {get_translation(lang, 'yoq')}"

    markup = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=get_translation(lang, "start_quiz"), callback_data=f"{callback_prefix}:{test_uid}")]]
    )

    description = test_info["description"] or get_translation(lang, "no_description")
    quiz_text = (
        f"📌 <b>{test_info['title']}</b>\n"
        f"🔗 <b>{get_translation(lang, 'quiz_uid')}</b>: <code>{test_uid}</code>\n"
        f"📖 <b>{get_translation(lang, 'quiz_description')}</b>: {description}\n\n"
        f"📊 <b>{get_translation(lang, 'question_count')}</b>: {question_count}\n"
        f"{prize_text}\n"
        f"{winner_text}"
    )

    banner = BannerData(
        text=quiz_text,
        markup=markup,
        media=_resolve_media_file(test_info["banner_url"]),
    )

    return lang, banner, None


async def _send_banner(message: Message, banner: BannerData) -> None:
    """Send ``banner`` using ``message`` context."""

    if banner.media:
        await message.answer_photo(
            photo=banner.media,
            caption=banner.text,
            parse_mode="HTML",
            reply_markup=banner.markup,
        )
    else:
        await message.answer(banner.text, parse_mode="HTML", reply_markup=banner.markup)



async def show_test_banner_group(message: Message, user_id: int, test_uid: str) -> None:
    """Send quiz banner for groups with a dedicated callback prefix."""

    _lang, banner, error = await _prepare_test_banner(user_id, test_uid, "start_quiz_group")

    if error:
        await message.answer(error)
        return

    if banner:
        await _send_banner(message, banner)
    else:
        logger.warning("No banner generated for test_uid=%s", test_uid)


async def show_test_banner(message: Message, user_id: int, test_uid: str) -> None:
    """Send quiz banner for private chats."""

    _lang, banner, error = await _prepare_test_banner(user_id, test_uid, "start_quiz")

    if error:
        await message.answer(error)
        return

    if banner:
        await _send_banner(message, banner)
    else:
        logger.warning("No banner generated for test_uid=%s", test_uid)

async def show_ad_if_available(chat_id: int, user_id: int, lang_code: int):
    try:
        ad_row = await db.fetchone(
            """
            SELECT ad_uid, ad_text, ad_addition, media_type, media_url, display_time
            FROM ads
            WHERE ad_type = 'testinterval'
            AND FIND_IN_SET(%s, target_languages)
            AND start_time <= NOW() AND end_time >= NOW()
            ORDER BY RAND()
            LIMIT 1
            """, (lang_code,)
        )

        if ad_row:
            ad_uid, ad_text, ad_addition, media_type, media_url, display_time = ad_row

            if media_type == "photo":
                message = await bot.send_photo(chat_id, photo=media_url, caption=ad_text)
            elif media_type == "video":
                message = await bot.send_video(chat_id, video=media_url, caption=ad_text)
            else:
                message = await bot.send_message(chat_id, ad_text)

            await db.execute("UPDATE ads SET sent_count = sent_count + 1 WHERE ad_uid = %s", (ad_uid,))

            countdown_message = await bot.send_message(chat_id, str(display_time))
            for i in range(display_time - 1, 0, -1):
                await asyncio.sleep(1)
                await countdown_message.edit_text(str(i))
            await asyncio.sleep(1)
            await countdown_message.delete()
        else:
            await bot.send_message(chat_id, "Hozircha reklama mavjud emas.")
    except Exception as e:
        print(f"Reklama ko'rsatishda xato: {e}")


import random
import asyncio
from datetime import datetime
from aiogram import Bot
from aiogram.types import Message

MEDIA_PATH = MEDIA_ROOT  # Fayllarni saqlash yo‘li


async def send_question(user_id, test_uid, question_id):
    try:
        # Savollar sonini olish
        query = """
            SELECT COUNT(*) AS total_questions
            FROM questions
            WHERE test_uid = %s
        """
        result = await db.fetchone(query, (test_uid,))
        total_questions = result["total_questions"]

        # Joriy savolni yuborish
        query = """
            SELECT COUNT(*) AS sent_questions
            FROM polls
            WHERE test_uid = %s AND user_id = %s
        """
        result = await db.fetchone(query, (test_uid, user_id))
        sent_questions = result["sent_questions"] + 1  # Hozirgi savolni hisobga olish

        # Savol va media ma'lumotlarini olish
        query = """
            SELECT question_text, addition, media_type 
            FROM questions 
            WHERE test_uid = %s AND question_id = %s
        """
        question_row = await db.fetchone(query, (test_uid, question_id))

        if not question_row:
            await bot.send_message(chat_id=user_id, text=f"Xato: Savol topilmadi. ID: {question_id}")
            return

        question_text, media, media_type = question_row.values()

        # 🛑 Agar media None bo‘lsa, uni ishlatmaymiz
        if media and media_type:
            media_file_path = MEDIA_PATH / media  # Fayl yo‘lini yaratish
            if media_file_path.exists():  # Fayl mavjudligini tekshirish
                media_file = FSInputFile(media_file_path)

                # 📌 Media turiga qarab jo‘natish
                if media_type == "photo":
                    await bot.send_photo(chat_id=user_id, photo=media_file)
                elif media_type == "video":
                    await bot.send_video(chat_id=user_id, video=media_file)
                elif media_type == "document":
                    await bot.send_document(chat_id=user_id, document=media_file)
            else:
                print(f"Xato: {media_file_path} fayli topilmadi!")

        # ✅ Savol matni bilan variantlarni yaratish
        question_text = f"[{sent_questions}/{total_questions}] {question_text}"

        query = """
            SELECT answer_text, is_correct 
            FROM answers 
            WHERE test_uid = %s AND question_id = %s 
            ORDER BY place_id
        """
        answers = await db.fetchall(query, (test_uid, question_id))

        options = [(answer["answer_text"], answer["is_correct"]) for answer in answers]

        # Random variantlarni aralashtirish
        random_options = await check_random_options(test_uid)
        if random_options:
            random.shuffle(options)

        correct_option_index = next((index for index, (_, is_correct) in enumerate(options) if is_correct == 1), None)
        options_text = [answer_text for answer_text, _ in options]
        time_quiz = await get_time_quiz_by_test_uid(test_uid)

        # ✅ Pollni yuborish
        poll_message = await bot.send_poll(
            chat_id=user_id,
            question=question_text,
            options=options_text,
            type="quiz",
            correct_option_id=correct_option_index,
            is_anonymous=False,
            open_period=time_quiz,
            close_date=time_quiz
        )

        # ✅ Poll ma'lumotlarini saqlash
        query = """
            INSERT INTO polls (user_id, poll_id, message_id, question_id, test_uid, sent_time, correct_option_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """
        await db.execute(query, (
            user_id, poll_message.poll.id, poll_message.message_id, question_id, test_uid, datetime.now(),
            correct_option_index
        ))

        # time_quiz kutib, javobni tekshirish
        await asyncio.sleep(time_quiz)

        query = """
                        SELECT COUNT(*) AS answer_count
                        FROM user_answers 
                        WHERE poll_id = %s AND user_id = %s
                    """
        result = await db.fetchone(query, (poll_message.poll.id, user_id))
        answer_count = result["answer_count"]

        if answer_count == 0:
            # ✅ Pollni o‘chirish (delete_message)
            try:
                await bot.delete_message(chat_id=user_id, message_id=poll_message.message_id)
            except Exception as e:
                print(f"Xabarni o‘chirishda xato: {e}")

            # Agar javob bo'lmasa, skipped sifatida saqlash
            query = """
                            INSERT INTO user_answers (user_id, poll_id, test_uid, question_id, answer_text, is_correct, skipped, answered_at, selected_option_index)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """
            await db.execute(query, (
                user_id,
                poll_message.poll.id,
                test_uid,
                question_id,
                "Tashlab ketildi",  # Javob matni
                0,  # To'g'ri emas
                1,  # Skipped
                None,  # Javob vaqti yo'q
                None  # Variant tanlanmagan
            ))

            # Keyingi savolni yuborish
            await send_next_question(user_id, test_uid)
    except Exception as e:
        print(f"❌ Xato: {e}")


async def send_next_question(user_id, test_uid):
    """
    Keyingi savolni yuborish funksiyasi.
    """
    try:
        lang = await get_user_language(user_id)

        # Testdagi barcha savollarni olish
        all_questions_query = "SELECT question_id FROM questions WHERE test_uid = %s"
        all_questions = [row["question_id"] for row in await db.fetchall(all_questions_query, (test_uid,))]

        if not all_questions:
            await bot.send_message(chat_id=user_id, text=get_translation(lang, "notfound_questions"))
            return

        # Foydalanuvchi javob bergan savollarni olish
        sent_questions_query = "SELECT question_id FROM polls WHERE user_id = %s AND test_uid = %s"
        sent_questions = [row["question_id"] for row in await db.fetchall(sent_questions_query, (user_id, test_uid))]

        # Qolgan savollarni aniqlash
        remaining_questions = list(set(all_questions) - set(sent_questions))
        if not remaining_questions:
            await bot.send_message(chat_id=user_id, text=get_translation(lang, "completed_test"))
            await send_results(user_id, test_uid)
            await asyncio.sleep(2)

            # Test yakunlanganda completed ni yangilash
            update_completed_query = """
                UPDATE test_results 
                SET completed = 1 
                WHERE user_id = %s AND test_uid = %s
            """
            await db.execute(update_completed_query, (user_id, test_uid))

            # To'g'ri javoblar sonini aniqlash
            correct_count_query = """
                SELECT COUNT(*) AS correct_count 
                FROM polls 
                WHERE user_id = %s AND test_uid = %s AND is_correct = 1
            """
            correct_result = await db.fetchone(correct_count_query, (user_id, test_uid))
            correct_count = correct_result["correct_count"] if correct_result else 0

            if correct_count == len(all_questions):
                winner_check_query = """
                    SELECT COUNT(*) AS winners_count 
                    FROM test_results 
                    WHERE test_uid = %s AND is_winner = 1
                """
                winner_result = await db.fetchone(winner_check_query, (test_uid,))
                winner_count = winner_result["winners_count"] if winner_result else 0

                if winner_count == 0:
                    prize_coins = 100  # Mukofot miqdori (misol tariqasida 100 tanga)
                    update_balance_query = "UPDATE users SET balance = balance + %s WHERE user_id = %s"
                    await db.execute(update_balance_query, (prize_coins, user_id))

                    insert_winner_query = """
                        INSERT INTO test_results (user_id, test_uid, is_winner) 
                        VALUES (%s, %s, 1)
                    """
                    await db.execute(insert_winner_query, (user_id, test_uid))

                    await bot.send_message(
                        chat_id=user_id,
                        text=f"{get_translation(lang, 'congratulations').format(prize_coins=prize_coins)}"
                    )
                else:
                    await bot.send_message(
                        chat_id=user_id,
                        text="Testda allaqachon g‘olib aniqlangan. Baribir qatnashganingiz uchun rahmat!"
                    )
            else:
                await bot.send_message(chat_id=user_id,
                                       text="Testni yakunladingiz. Barcha savollarga to'g'ri javob bermadingiz.")
            return

        # Keyingi savolni yuborish
        random_question = await check_random_question(test_uid)
        question_id = random.choice(remaining_questions) if random_question else min(remaining_questions)
        await send_question(user_id, test_uid, question_id)

    except Exception as e:
        print(f"Xato: {e}")

async def get_time_quiz_by_test_uid(test_uid):
    """
    Test UID bo'yicha time_quiz qiymatini qaytaradi.
    """
    try:
        query = "SELECT time_quiz FROM tests WHERE test_uid = %s"
        result = await db.fetchone(query, (test_uid,))
        return result["time_quiz"] if result else None
    except Exception as e:
        print(f"Error: {e}")
        return None

async def check_random_question(test_uid):
    """
    Test UID bo'yicha random_question qiymatini qaytaradi.
    """
    try:
        query = "SELECT random_question FROM tests WHERE test_uid = %s"
        result = await db.fetchone(query, (test_uid,))
        return result["random_question"] == 1 if result else False
    except Exception as e:
        print(f"Error: {e}")
        return False


async def check_random_options(test_uid):
    """
    Test UID bo'yicha random_options qiymatini qaytaradi.
    """
    try:
        query = "SELECT random_options FROM tests WHERE test_uid = %s"
        result = await db.fetchone(query, (test_uid,))
        return result["random_options"] == 1 if result else False
    except Exception as e:
        print(f"Error: {e}")
        return False


async def send_results(user_id, test_uid):
    """
    Foydalanuvchining test natijalarini hisoblash va test ma'lumotlarini qo'shib yuborish.
    """
    try:
        lang = await get_user_language(user_id)

        # Foydalanuvchining test natijalarini olish
        query = """
            SELECT is_correct, skipped 
            FROM user_answers 
            WHERE user_id = %s AND test_uid = %s
        """
        user_answers = await db.fetchall(query, (user_id, test_uid))

        # To‘g‘ri va noto‘g‘ri javoblarni hisoblash
        correct_answers = sum(1 for ans in user_answers if ans["is_correct"] == 1 and ans["skipped"] == 0)
        wrong_answers = sum(1 for ans in user_answers if ans["is_correct"] == 0 and ans["skipped"] == 0)
        skipped_questions = sum(1 for ans in user_answers if ans["skipped"] == 1)

        # Test ma'lumotlarini olish (title va description)
        query = """
            SELECT test_uid, title, description
            FROM tests
            WHERE test_uid = %s
        """
        test_info = await db.fetchone(query, (test_uid,))

        if not test_info:
            await bot.send_message(chat_id=user_id, text="Xato: Test ma'lumotlari topilmadi.")
            return

        test_uid = test_info["test_uid"]
        test_title = test_info["title"]
        test_description = test_info["description"]

        # Test natijalarini foydalanuvchiga yuborish
        result_text = (
            f"📌 *{get_translation(lang, 'test_results')}*\n\n"
            f"🆔 *Test ID:* `{test_uid}`\n"
            f"📖 *{get_translation(lang, 'quiz_title')}:* {test_title}\n"
            f"📝 *{get_translation(lang, 'quiz_description')}* {test_description}\n\n"
            f"✅ {get_translation(lang, 'correct_answers')} *{correct_answers}*\n"
            f"❌ {get_translation(lang, 'wrong_answers')} *{wrong_answers}*\n"
            f"⌛️ {get_translation(lang, 'missed')} *{skipped_questions}*\n"
        )

        await save_test_results(user_id, test_uid, correct_answers, wrong_answers, skipped_questions)

        await bot.send_message(chat_id=user_id, text=result_text, parse_mode="Markdown")

    except Exception as e:
        print(f"Xato: {e}")


async def check_and_start_test(user_id, test_uid):
    """
    Testni boshlashga ruxsatni tekshirish funksiyasi.
    """
    try:
        lang = await get_user_language(user_id)

        # Foydalanuvchi ushbu testni allaqachon boshlaganmi tekshirish
        query = "SELECT COUNT(*) AS count FROM polls WHERE user_id = %s AND test_uid = %s"
        result = await db.fetchone(query, (user_id, test_uid))
        count = result["count"] if result else 0

        if count > 0:
            await bot.send_message(chat_id=user_id, text=get_translation(lang, "already_test"))
            return False

        return True
    except Exception as e:
        print(f"Xato: {e}")
        return False



async def get_prize_for_test(test_uid: str) -> float:
    """
    Testga tegishli prize qiymatini olish.
    """
    try:
        query = "SELECT prize FROM tests WHERE test_uid = %s"
        result = await db.fetchone(query, (test_uid,))
        if result is None:
            raise ValueError("Test topilmadi yoki prize ma'lumoti mavjud emas.")
        return result["prize"]
    except Exception as e:
        print(f"Xatolik yuz berdi: {e}")
        return 0.0



async def save_test_results(user_id, test_uid, correct_answers, wrong_answers, skipped_questions):
    """
    Foydalanuvchining test natijalarini saqlash.
    """
    try:
        total_score = correct_answers
        query = """
            INSERT INTO test_results (user_id, test_uid, correct_answers, wrong_answers, skipped_questions, total_score, test_completed_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """
        await db.execute(query, (user_id, test_uid, correct_answers, wrong_answers, skipped_questions, total_score, datetime.now()))
    except Exception as e:
        print(f"Xato: {e}")


async def add_question(test_uid, question, question_id):
    """
    Bazaga yangi savol qo'shish.
    """
    try:
        query = """
            INSERT INTO questions (test_uid, question_text, question_id) 
            VALUES (%s, %s, %s)
        """
        await db.execute(query, (test_uid, question, question_id))
    except Exception as e:
        print(f"Xato: {e}")

async def add_answer(question_id, test_uid, text, is_correct, option_index):
    """
    Bazaga yangi javob variantini qo'shish.
    """
    try:
        query = """
            INSERT INTO answers (question_id, test_uid, answer_text, is_correct, place_id)
            VALUES (%s, %s, %s, %s, %s)
        """
        await db.execute(query, (question_id, test_uid, text, is_correct, option_index))
    except Exception as e:
        print(f"Xato: {e}")

async def get_user_info(user_id):
    """Foydalanuvchi ma'lumotlarini olish."""
    await db.check_connection()  # Ulanishni tekshirish
    query = "SELECT * FROM users WHERE user_id = %s"
    return await db.fetchone(query, (user_id,))

async def insert_new_user(user_id, first_name, last_name, username, lang):
    """Yangi foydalanuvchini bazaga qo'shish"""
    query = """
        INSERT INTO users (user_id, fname, lname, username, ref, refbalance, balance, lang, subcr, verified, referred_by)
        VALUES (%s, %s, %s, %s, 0, 0, 0, %s, 0, 0, NULL)
    """
    await db.execute(query, (user_id, first_name, last_name or "", username or "", lang))

async def update_referral(referrer_id, user_id):
    """Referal tizimini yangilash"""
    query = """
        UPDATE users SET ref = ref + 1, refbalance = refbalance + 1 WHERE user_id = %s
    """
    await db.execute(query, (referrer_id,))
    query = "UPDATE users SET referred_by = %s WHERE user_id = %s"
    await db.execute(query, (referrer_id, user_id))

async def get_test_info(test_uid):
    """Test ma'lumotlarini olish"""
    query = "SELECT * FROM tests WHERE test_uid = %s"
    return await db.fetchone(query, (test_uid,))



async def is_test_active(test_uid):
    """Testning faolligini tekshirish"""
    query = "SELECT status FROM tests WHERE test_uid = %s"
    result = await db.fetchone(query, (test_uid,))
    return result and result["status"] == 1


async def get_user_coin_balance_and_value(user_id: int):
    """
    Foydalanuvchining balansidagi tangalar va hisoblangan valyutadagi qiymatini olish.
    """
    await db.check_connection()  # Ulanish buzilgan bo‘lsa, qayta ulash

    # Foydalanuvchi balansini va valyutasini olish
    user_data = await db.fetchone("SELECT balance, currency FROM users WHERE user_id = %s", (user_id,))
    if not user_data:
        return None, None, None

    coin_balance, currency = user_data["balance"], user_data["currency"]

    # Valyuta kursini olish
    currency_map = {1: "UZS", 2: "RUB", 3: "USD"}
    currency_name = currency_map.get(currency)

    if not currency_name:
        return coin_balance, None, None

    rate_data = await db.fetchone("SELECT rate FROM admin WHERE currency_name = %s", (currency_name,))
    if not rate_data:
        return coin_balance, None, None

    rate = rate_data["rate"]
    calculated_balance = coin_balance * rate
    return coin_balance, calculated_balance, currency_name



async def handle_balance(user_id: int,message:Message):

    user_id = user_id
    lang = await get_user_language(user_id)  # Foydalanuvchining tilini olish
    coin_balance, calculated_value, currency = await get_user_coin_balance_and_value(user_id)

    if coin_balance is None:
        await message.answer(get_translation(lang, "user_notfound"))
        return

    # Balans xabari
    balance_message = (
        f"💰 {get_translation(lang, 'your_balance')}: {coin_balance} {get_translation(lang, 'coins')}\n"
        f"💱 {get_translation(lang, 'balance_value')}: {calculated_value:.2f} {currency}\n\n"
        f"{get_translation(lang, 'choose_action')}"
    )

    balance_menu = create_balance_keyboard(lang)  # Asosiy menyu tugmalari
    await message.answer(balance_message, reply_markup=balance_menu)


async def update_user_balance(user_id: int, stars: int) -> None:
    """
    Foydalanuvchining balansini yangilash.
    :param user_id: Telegram foydalanuvchi ID
    :param stars: Qo'shiladigan Telegram Stars miqdori
    """
    try:
        # Check connection and reconnect if needed
        await db.check_connection()

        # Update the user's balance
        query = "UPDATE users SET balance = balance + %s WHERE user_id = %s"
        await db.execute(query, (stars, user_id))

        print(f"Balans yangilandi: User ID = {user_id}, Stars = {stars}")
    except Exception as e:
        print(f"Balansni yangilashda xatolik yuz berdi: {e}")


async def get_user_coin_balance(user_id: int) -> int:
    """
    Foydalanuvchining Telegram Stars (XTR) balansini olish.
    :param user_id: Telegram foydalanuvchi ID
    :return: Telegram Stars miqdori
    """
    try:
        # Check connection and reconnect if needed
        await db.check_connection()

        # Fetch the user's balance
        query = "SELECT balance FROM users WHERE user_id = %s"
        result = await db.fetchone(query, (user_id,))

        if result:
            return result['balance']  # Foydalanuvchining balansi
        else:
            print(f"Foydalanuvchi topilmadi: User ID = {user_id}")
            return None
    except Exception as e:
        print(f"Balansni olishda xatolik yuz berdi: {e}")
        return None












def get_currency_name(currency_id: int) -> str:
    """
    Valyuta identifikatorini nomga o'zgartirish.
    """
    currency_map = {1: "UZS", 2: "RUB", 3: "USD"}
    return currency_map.get(currency_id, "UZS")




### **🔍 AI'dan kelgan testni parsing qilish**
import re

async def parse_ai_generated_quiz(quiz_text):
    """
    AI yaratgan testni parsing qiladi.
    (Savol, 1. Javob 1, 2. Javob 2, 3. Javob 3, 4. Javob 4, To‘g‘ri javob raqami, Rasm URL yoki None)
    """
    # ✅ DOTALL bilan har qanday qator ajratish
    pattern = r"\((.*?),\s*1\.\s*(.*?),\s*2\.\s*(.*?),\s*3\.\s*(.*?),\s*4\.\s*(.*?),\s*(\d+),\s*(.*?)\)"
    matches = re.findall(pattern, quiz_text, re.DOTALL)  

    parsed_questions = []

    for idx, match in enumerate(matches, start=1):
        question_text = match[0].strip()
        options = [match[i].strip() for i in range(1, 5)]
        correct_option_index = int(match[5]) - 1  # AI 1 dan boshlab sanaydi, biz esa 0 dan
        image_url = match[6].strip()

        # ✅ Agar rasm URL mavjud bo‘lmasa, "None" qilish
        if image_url.lower() == "none":
            image_url = None

        parsed_questions.append({
            "question_id": idx,
            "question_text": question_text,
            "answers": [(options[i], 1 if i == correct_option_index else 0) for i in range(4)],
            "image_url": image_url  # ✅ Endi har doim mavjud bo‘ladi
        })

    print("📌 **Parsing natijasi:**", parsed_questions)  # ✅ Debug uchun
    return parsed_questions


### **📥 AI generatsiya qilgan testni SQL bazaga saqlash**
async def save_quiz_to_db(test_uid, parsed_questions):
    """
    AI tomonidan yaratilgan testni bazaga saqlaydi.
    """
    current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    question_values = []
    answer_values = []

    for question in parsed_questions:
        question_id = question["question_id"]
        question_text = question["question_text"]
        image_url = question.get("image_url", None)  # ✅ Har doim mavjud bo‘lishini ta’minlaymiz
        media_type = "photo" if image_url else "text"

        # **Savollarni ro‘yxatga qo‘shish**
        question_values.append((question_id, test_uid, question_text, current_time, image_url, media_type))

        # **Javoblarni ro‘yxatga qo‘shish**
        for idx, (answer_text, is_correct) in enumerate(question["answers"]):
            answer_values.append((question_id, test_uid, answer_text, is_correct, idx))

    print("📌 **Bazaga ketayotgan savollar:**", question_values)
    print("📌 **Bazaga ketayotgan javoblar:**", answer_values)

    # **Savollarni bazaga qo'shish**
    if question_values:
        question_query = """
            INSERT INTO questions (question_id, test_uid, question_text, last_question_time, addition, media_type)
            VALUES (%s, %s, %s, %s, %s, %s)
        """
        await db.executemany(question_query, question_values)

    # **Javoblarni bazaga qo'shish**
    if answer_values:
        answer_query = """
            INSERT INTO answers (question_id, test_uid, answer_text, is_correct, place_id)
            VALUES (%s, %s, %s, %s, %s)
        """
        await db.executemany(answer_query, answer_values)

    return test_uid

async def get_quiz_data(test_uid):
    """Bazadan quiz ma'lumotlarini olish."""
    return await db.fetchone(
        """
        SELECT title, description, status, 
               (SELECT COUNT(*) FROM questions WHERE test_uid = %s) AS question_count
        FROM tests WHERE test_uid = %s
        """,
        (test_uid, test_uid),
    )