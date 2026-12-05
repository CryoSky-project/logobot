# -*- coding: utf-8 -*-
"""
LogoBot - Telegram orqali fayllarga (PDF, ZIP, CBZ, rasm va boshqa hujjatlarga) logotip qo'yish.
- Barcha fayllar QAT'IY KETMA-KETLIKDA BITTADAN (1-by-1) ishlanadi.
- Albomlar (media group) va yakkalik fayllar to'liq qo'llab-quvvatlanadi.
- Local Bot API orqali katta fayllarni yuborish imkoniyati qo'shildi.
"""

from __future__ import annotations
import gc
import io
import os
import math
import time
import uuid
import shutil
import sqlite3
import asyncio
import logging
import zipfile
import html
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple

import aiohttp
from dotenv import load_dotenv
import pymupdf as fitz  # PyMuPDF
from PIL import Image, ImageOps
from aiohttp import web

# Katta o'lchamli webtoon/manga rasmlarida DecompressionBombError oldini olish
Image.MAX_IMAGE_PIXELS = None

from aiogram import Bot, Dispatcher, Router, F, BaseMiddleware
from aiogram.enums import ParseMode
from aiogram.types import (
    Message,
    InputMediaPhoto,
    InputMediaDocument,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    TelegramObject
)
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.methods.base import Response
from pydantic import ValidationError


class CompatAiohttpSession(AiohttpSession):
    """Local Bot API va yangi aiogram versiyalari o'rtasidagi javob (Response[BotFullInfo] va b.) mosligini ta'minlaydi."""

    def check_response(
        self, bot: Bot, method: Any, status_code: int, content: str
    ) -> Any:
        try:
            return super().check_response(bot=bot, method=method, status_code=status_code, content=content)
        except Exception as orig_err:
            try:
                json_data = self.json_loads(content)
            except Exception:
                raise orig_err

            if not (200 <= status_code <= 226) or not isinstance(json_data, dict) or not json_data.get("ok"):
                raise orig_err

            result = json_data.get("result")
            if isinstance(result, dict) and getattr(method, "__api_method__", "") == "getMe":
                result.setdefault("needs_inline_query_location", False)
                result.setdefault("has_topic_sidebar", False)
                result.setdefault("can_connect_to_business", False)
                result.setdefault("has_main_web_app", False)
                result.setdefault("has_topics_enabled", False)
                result.setdefault("allows_users_to_create_topics", False)
                result.setdefault("can_manage_bots", False)
                result.setdefault("supports_join_request_queries", False)
                result.setdefault("supports_guest_queries", False)
                if "active_usernames" not in result and result.get("username"):
                    result["active_usernames"] = [result["username"]]

            response_type = Response[method.__returning__]  # type: ignore
            for _ in range(6):
                try:
                    return response_type.model_validate(json_data, context={"bot": bot})
                except ValidationError as verr:
                    patched = False
                    for err in verr.errors():
                        loc = err.get("loc") or ()
                        if not loc:
                            continue
                        target = json_data
                        for key in loc[:-1]:
                            if isinstance(target, dict) and key in target:
                                target = target[key]
                            elif isinstance(target, list) and isinstance(key, int) and 0 <= key < len(target):
                                target = target[key]
                            else:
                                target = None
                                break
                        if not isinstance(target, dict):
                            continue
                        last_key = loc[-1]
                        if not isinstance(last_key, str):
                            continue
                        etype = err.get("type", "")
                        if etype == "missing" and last_key not in target:
                            target[last_key] = False
                            patched = True
                        elif etype == "list_type" and target.get(last_key) is False:
                            target[last_key] = []
                            patched = True
                        elif etype == "int_type" and target.get(last_key) is False:
                            target[last_key] = 0
                            patched = True
                        elif etype == "string_type" and target.get(last_key) is False:
                            target[last_key] = ""
                            patched = True
                    if not patched:
                        raise orig_err
            raise orig_err

logging.basicConfig(level=logging.WARNING)

# =====================================================================
# SOZLAMALAR VA PAPKALAR
# =====================================================================
BASE_DIR = Path(__file__).resolve().parent

env_path = BASE_DIR / ".env"
if not env_path.exists():
    env_path = BASE_DIR.parent.parent / ".env"
if env_path.exists():
    load_dotenv(env_path)

BOT_TOKEN = os.getenv("BOT_TOKEN") or "8964013713:AAG8V-PHzHwl4T1n4-1W0VCkJtBnFVsqrbw"
PORT = int(os.getenv("PORT", "8000"))
LOCAL_API_URL = os.getenv("LOCAL_API_URL") or "http://157.173.110.5:8081"
if os.getenv("RENDER"):
    if "localhost" in LOCAL_API_URL or "127.0.0.1" in LOCAL_API_URL or not LOCAL_API_URL:
        LOCAL_API_URL = "http://157.173.110.5:8081"
DB_PATH = BASE_DIR / "logobot.db"

SAVED_LOGOS_DIR = BASE_DIR / "saved_logos"
SAVED_LOGOS_DIR.mkdir(parents=True, exist_ok=True)
REMOVE_TARGETS_DIR = BASE_DIR / "remove_targets"
REMOVE_TARGETS_DIR.mkdir(parents=True, exist_ok=True)

# Qat'iy ketma-ket (1-by-1) ishlash uchun Global Navbat (Queue)
task_queue = None
health_server_started = False
worker_task = None
USING_LOCAL_API = False
ACTIVE_API_LIMIT_MB = 50

# =====================================================================
# SQLITE MA'LUMOTLAR BAZASI
# =====================================================================
def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db() -> None:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            saved_logo TEXT,
            files_count INTEGER DEFAULT 0,
            created_at TEXT,
            last_active TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS admins (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            added_by INTEGER,
            created_at TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS file_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            file_name TEXT,
            file_type TEXT,
            processed_at TEXT
        )
    """)
    conn.commit()

    env_admins_str = os.getenv("ADMIN_IDS", "7052955513")
    parsed_env_admins = [int(x.strip()) for x in env_admins_str.split(",") if x.strip().isdigit()]
    initial_admins = list(set(parsed_env_admins + [7052955513]))

    cursor.execute("SELECT COUNT(*) as count FROM admins")
    row = cursor.fetchone()
    if row and row["count"] == 0:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for adm_id in initial_admins:
            cursor.execute("""
                INSERT OR IGNORE INTO admins (user_id, username, full_name, added_by, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (adm_id, "SuperAdmin", "Bosh Admin", 0, now_str))
        conn.commit()
    conn.close()

def is_admin(user_id: int) -> bool:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT user_id FROM admins WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    conn.close()
    if row:
        return True
    env_admins_str = os.getenv("ADMIN_IDS", "7052955513")
    if str(user_id) in [x.strip() for x in env_admins_str.split(",")]:
        return True
    return False

def get_admins() -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM admins ORDER BY created_at ASC")
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]

def add_admin(user_id: int, username: Optional[str] = None, full_name: Optional[str] = None, added_by: Optional[int] = None) -> bool:
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            INSERT OR REPLACE INTO admins (user_id, username, full_name, added_by, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (user_id, username, full_name, added_by, now_str))
        conn.commit()
        conn.close()
        return True
    except Exception:
        return False

def remove_admin(user_id: int) -> bool:
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM admins WHERE user_id = ?", (user_id,))
        conn.commit()
        conn.close()
        return True
    except Exception:
        return False

def add_or_update_user(user_id: int, username: Optional[str] = None, full_name: Optional[str] = None) -> None:
    conn = get_db_connection()
    cursor = conn.cursor()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    if row:
        cursor.execute("""
            UPDATE users SET username = ?, full_name = ?, last_active = ? WHERE user_id = ?
        """, (username, full_name, now_str, user_id))
    else:
        cursor.execute("""
            INSERT INTO users (user_id, username, full_name, created_at, last_active)
            VALUES (?, ?, ?, ?, ?)
        """, (user_id, username, full_name, now_str, now_str))
    conn.commit()
    conn.close()

def get_user_saved_logo(user_id: int) -> Optional[str]:
    logo_path = SAVED_LOGOS_DIR / f"logo_{user_id}.png"
    if logo_path.exists():
        return str(logo_path)
    return None

def set_user_saved_logo(user_id: int, source_path: str) -> str:
    target_path = SAVED_LOGOS_DIR / f"logo_{user_id}.png"
    try:
        with Image.open(source_path) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
            img.save(target_path, "PNG", optimize=True)
    except Exception:
        shutil.copyfile(source_path, target_path)
    return str(target_path)

def clear_user_saved_logo(user_id: int) -> None:
    logo_path = SAVED_LOGOS_DIR / f"logo_{user_id}.png"
    if logo_path.exists():
        try:
            os.remove(logo_path)
        except Exception:
            pass

def log_processed_file(user_id: int, file_name: str, file_type: str) -> None:
    conn = get_db_connection()
    cursor = conn.cursor()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute("""
        INSERT INTO file_logs (user_id, file_name, file_type, processed_at)
        VALUES (?, ?, ?, ?)
    """, (user_id, file_name, file_type, now_str))
    cursor.execute("""
        UPDATE users SET files_count = files_count + 1, last_active = ? WHERE user_id = ?
    """, (now_str, user_id))
    conn.commit()
    conn.close()


# =====================================================================
# AIOGRAM ROUTER VA MIDDLEWARE
# =====================================================================
router = Router()

class AdminOnlyMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: TelegramObject, data: Dict[str, Any]):
        user = data.get("event_from_user")
        if not user:
            return await handler(event, data)
        
        user_id = user.id
        add_or_update_user(user_id, user.username, user.full_name)

        if not is_admin(user_id):
            if isinstance(event, Message):
                await event.answer(
                    "⛔ <b>Kechirasiz, ushbu botdan faqat tasdiqlangan adminlar foydalana oladi.</b>\n"
                    f"Sizning Telegram ID: <code>{user_id}</code>",
                    parse_mode="HTML"
                )
            elif isinstance(event, CallbackQuery):
                await event.answer("⛔ Faqat tasdiqlangan adminlar uchun!", show_alert=True)
            return

        return await handler(event, data)

router.message.middleware(AdminOnlyMiddleware())
router.callback_query.middleware(AdminOnlyMiddleware())

class BotStates(StatesGroup):
    waiting_for_new_logo = State()
    waiting_for_permanent_logo = State()
    waiting_for_files = State()
    waiting_for_admin_id = State()
    waiting_for_cleaner_target = State()
    waiting_for_cleaner_files = State()


# --- KEYBOARDS ---
def main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📁 File logo qo'yish")],
            [KeyboardButton(text="🗑️ Keraksiz sahifani o'chirish")],
            [KeyboardButton(text="🖼️ Doimiy logotip"), KeyboardButton(text="👥 Adminlar")]
        ],
        resize_keyboard=True
    )

def files_receiving_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🔙 Bekor qilish (Asosiy menyuga qaytish)")]
        ],
        resize_keyboard=True
    )

def cancel_to_main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🔙 Asosiy menyu")]
        ],
        resize_keyboard=True
    )

def logo_choice_kb(has_saved_logo: bool) -> InlineKeyboardMarkup:
    buttons = []
    if has_saved_logo:
        buttons.append([InlineKeyboardButton(text="⭐ Saqlangan logoni qo'yish", callback_data="choice_saved_logo")])
    buttons.append([InlineKeyboardButton(text="📸 Yangi logo qo'yish", callback_data="choice_new_logo")])
    buttons.append([InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_action")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def saved_logo_menu_kb(has_saved_logo: bool) -> InlineKeyboardMarkup:
    buttons = []
    if has_saved_logo:
        buttons.append([InlineKeyboardButton(text="🗑️ Saqlangan logoni o'chirish", callback_data="del_saved_logo")])
    buttons.append([InlineKeyboardButton(text="📸 Yangi doimiy logo yuklash", callback_data="upload_permanent_logo")])
    buttons.append([InlineKeyboardButton(text="❌ Yopish", callback_data="cancel_action")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def admin_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Admin qo'shish", callback_data="admin_add_prompt")],
        [InlineKeyboardButton(text="➖ Adminni o'chirish", callback_data="admin_remove_list")],
        [InlineKeyboardButton(text="🔙 Yopish", callback_data="cancel_action")]
    ])


# =====================================================================
# FAYLLARNI QAYTA ISHLASH FUNKSIYALARI (PDF, ZIP, CBZ, RASMLAR)
# =====================================================================

def make_telegram_thumbnail(image_path: str, thumb_path: str) -> str:
    try:
        with Image.open(image_path) as img:
            img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((320, 320), Image.Resampling.LANCZOS)
            img.save(thumb_path, "JPEG", quality=85, optimize=True)
    except Exception:
        blank = Image.new("RGB", (320, 320), color=(40, 40, 40))
        blank.save(thumb_path, "JPEG")
    return thumb_path


def process_pdf_file(input_path: str, output_path: str, cover_path: Optional[str] = None) -> str:
    if not cover_path or not os.path.exists(cover_path):
        shutil.copyfile(input_path, output_path)
        return output_path

    doc = None
    try:
        doc = fitz.open(input_path)
        if doc.is_encrypted or len(doc) == 0:
            doc.close()
            doc = None
            shutil.copyfile(input_path, output_path)
            return output_path

        first_page_rect = doc[0].rect
        pw = first_page_rect.width if first_page_rect.width > 0 else 595.0

        try:
            with Image.open(cover_path) as cimg:
                cw, ch = cimg.size
        except Exception:
            cw, ch = 800, 800

        cover_page_h = pw * (ch / cw) if cw > 0 else pw * 1.414

        # Katta PDF fayllarda avval inkremental saqlashni sinab ko'ramiz (minimal RAM va 0.1s tezlik)
        saved_ok = False
        if doc.can_save_incrementally():
            try:
                doc.close()
                doc = None
                shutil.copyfile(input_path, output_path)
                doc = fitz.open(output_path)
                front_page = doc.new_page(0, width=pw, height=cover_page_h)
                front_page.insert_image(front_page.rect, filename=cover_path, keep_proportion=True)
                doc.saveIncr()
                doc.close()
                doc = None
                saved_ok = True
            except Exception as incr_err:
                logging.warning(f"Incremental PDF save fallback: {incr_err}")
                if doc is not None:
                    try:
                        doc.close()
                    except Exception:
                        pass
                    doc = None
                if os.path.exists(output_path):
                    try:
                        os.remove(output_path)
                    except Exception:
                        pass

        if not saved_ok:
            doc = fitz.open(input_path)
            front_page = doc.new_page(0, width=pw, height=cover_page_h)
            front_page.insert_image(front_page.rect, filename=cover_path, keep_proportion=True)
            # garbage=0, deflate=False — mavjud siqilgan oqimlarni qayta siqmasdan tez va kam RAM bilan saqlaydi
            doc.save(output_path, garbage=0, deflate=False)
            doc.close()
            doc = None
    except Exception as err:
        logging.warning(f"PDF processing fallback to original: {err}")
        shutil.copyfile(input_path, output_path)
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        try:
            fitz.TOOLS.store_shrink(100)
        except Exception:
            pass
        gc.collect()
    return output_path


def process_archive_file(input_path: str, output_path: str, cover_path: Optional[str] = None) -> str:
    if not cover_path or not os.path.exists(cover_path):
        shutil.copyfile(input_path, output_path)
        return output_path

    try:
        cover_ext = Path(cover_path).suffix.lower() or ".png"
        cover_name = f"00000_cover{cover_ext}"

        with zipfile.ZipFile(input_path, "r") as z_in:
            existing_names = {i.filename for i in z_in.infolist()}
            while cover_name in existing_names:
                cover_name = f"00000_{uuid.uuid4().hex[:4]}_cover{cover_ext}"

            with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z_out:
                cover_info = zipfile.ZipInfo(cover_name, date_time=time.localtime()[:6])
                cover_info.compress_type = zipfile.ZIP_STORED
                with open(cover_path, "rb") as cf, z_out.open(cover_info, "w", force_zip64=True) as dst:
                    shutil.copyfileobj(cf, dst, 1024 * 1024)

                for item in z_in.infolist():
                    if item.is_dir() or item.filename.endswith('/'):
                        continue
                    out_info = zipfile.ZipInfo(item.filename, date_time=item.date_time)
                    out_info.compress_type = zipfile.ZIP_STORED
                    out_info.external_attr = item.external_attr
                    with z_in.open(item, "r") as src, z_out.open(out_info, "w", force_zip64=True) as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
    except Exception as err:
        logging.warning(f"Archive processing fallback to original: {err}")
        shutil.copyfile(input_path, output_path)
    finally:
        gc.collect()
    return output_path


def process_image_file(input_path: str, output_path: str, cover_path: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """Rasmga logotip qo'yadi. Qaytadi: (output_path, yangilangan_ext_yoki_None)."""
    if not cover_path or not os.path.exists(cover_path):
        shutil.copyfile(input_path, output_path)
        return output_path, None

    new_ext: Optional[str] = None
    try:
        with Image.open(input_path) as raw_base:
            base_img = ImageOps.exif_transpose(raw_base)
            ext = Path(output_path).suffix.lower()
            keep_alpha = ext in (".png", ".webp") and ("A" in base_img.getbands())
            work_img = base_img.convert("RGBA" if keep_alpha else "RGB")

            with Image.open(cover_path) as raw_logo:
                logo_img = ImageOps.exif_transpose(raw_logo).convert("RGBA")
                bw, bh = work_img.size
                lw, lh = logo_img.size
                scale = min((bw * 0.20) / max(1, lw), (bh * 0.20) / max(1, lh), 1.0)
                new_size = (max(1, int(lw * scale)), max(1, int(lh * scale)))
                logo_resized = logo_img.resize(new_size, Image.Resampling.LANCZOS)

                margin = max(5, int(bw * 0.02))
                pos = (max(0, bw - new_size[0] - margin), max(0, bh - new_size[1] - margin))
                work_img.paste(logo_resized, pos, logo_resized)

            # JPEG maksimal 65535 pikselni qo'llab-quvvatlaydi; uzun webtoon bo'lsa PNG ga o'tkazamiz
            if ext in (".jpg", ".jpeg") and max(work_img.size) > 65000:
                output_path = str(Path(output_path).with_suffix(".png"))
                new_ext = ".png"
                work_img.save(output_path, "PNG")
            elif ext in (".jpg", ".jpeg"):
                if work_img.mode != "RGB":
                    work_img = work_img.convert("RGB")
                work_img.save(output_path, "JPEG", quality=92, optimize=True)
            elif ext == ".webp":
                work_img.save(output_path, "WEBP", quality=92)
            else:
                work_img.save(output_path)
    except Exception as err:
        logging.warning(f"Image processing fallback to original: {err}")
        shutil.copyfile(input_path, output_path)
    finally:
        gc.collect()
    return output_path, new_ext


def is_image_message(message: Message) -> bool:
    if message.photo:
        return True
    if message.document:
        if message.document.mime_type and message.document.mime_type.startswith("image/"):
            return True
        if message.document.file_name:
            ext = Path(message.document.file_name).suffix.lower()
            if ext in ('.png', '.jpg', '.jpeg', '.webp', '.bmp'):
                return True
    return False


# =====================================================================
# KERAKSIZ SAHIFANI O'CHIRISH (YANGI KO'P BOSQICHLI MANGA CLEANER)
# =====================================================================
def _trim_uniform_borders_with_top(img: Image.Image, tol: int = 22) -> Tuple[Image.Image, int]:
    """Skrinshot yoki sahifa atrofidagi bir xil rangli bo'sh hoshiyalarni kesib tashlaydi va y-ofsetni qaytaradi."""
    gray = img.convert("L")
    w, h = gray.size
    if w < 16 or h < 16:
        return img, 0
    px = gray.load()
    sx = max(1, w // 32)
    sy = max(1, h // 32)

    def uni_row(y: int) -> bool:
        vals = [px[x, y] for x in range(0, w, sx)]
        return (max(vals) - min(vals)) <= tol

    def uni_col(x: int) -> bool:
        vals = [px[x, y] for y in range(0, h, sy)]
        return (max(vals) - min(vals)) <= tol

    top = 0
    while top < h - 16 and uni_row(top):
        top += 1
    bottom = h - 1
    while bottom > top + 16 and uni_row(bottom):
        bottom -= 1
    left = 0
    while left < w - 16 and uni_col(left):
        left += 1
    right = w - 1
    while right > left + 16 and uni_col(right):
        right -= 1

    if (right - left + 1) < w * 0.30 or (bottom - top + 1) < h * 0.30:
        return img, 0
    return img.crop((left, top, right + 1, bottom + 1)), top


def _trim_uniform_borders(img: Image.Image, tol: int = 22) -> Image.Image:
    cropped, _ = _trim_uniform_borders_with_top(img, tol=tol)
    return cropped


def _dhash_256(gray: Image.Image, size: int = 16) -> int:
    """256-bitli gradient dHash hisoblaydi."""
    small = gray.resize((size + 1, size), Image.Resampling.BILINEAR)
    px = list(small.getdata())
    bits = 0
    idx = 0
    for r in range(size):
        off = r * (size + 1)
        for c in range(size):
            if px[off + c] > px[off + c + 1]:
                bits |= (1 << idx)
            idx += 1
    return bits


def _ncc_vector(gray: Image.Image, size: Tuple[int, int]) -> Tuple[List[float], float, float]:
    """O'rtacha qiymati markazlashtirilgan piksel vektori va standart og'ishni qaytaradi."""
    small = gray.resize(size, Image.Resampling.BILINEAR)
    vals = list(small.getdata())
    n = len(vals)
    if n == 0:
        return [], 0.0, 0.0
    mean = sum(vals) / n
    centered = [v - mean for v in vals]
    norm = math.sqrt(sum(c * c for c in centered))
    std = norm / math.sqrt(n)
    return centered, norm, std


def _ncc_score(v1: List[float], n1: float, v2: List[float], n2: float) -> float:
    if n1 < 1e-6 or n2 < 1e-6:
        return 0.0
    return sum(a * b for a, b in zip(v1, v2)) / (n1 * n2)


def _resize_max_width(gray: Image.Image, max_w: int = 480) -> Image.Image:
    w, h = gray.size
    if w <= max_w:
        return gray
    new_h = max(1, int(round(h * (max_w / w))))
    return gray.resize((max_w, new_h), Image.Resampling.BILINEAR)


def _slide_ncc(
    big_gray: Image.Image,
    small_gray: Image.Image,
    width: int,
    stride: int = 1,
) -> Tuple[float, int, int]:
    """small_gray ni big_gray ichida vertikal sirpantirib eng mos joyini topadi."""
    bw, bh = big_gray.size
    sw, sh = small_gray.size
    b_scaled_h = max(width, int(round(bh * (width / max(1, bw)))))
    s_scaled_h = max(8, int(round(sh * (width / max(1, sw)))))
    if s_scaled_h >= b_scaled_h:
        return 0.0, 0, bh

    b_img = big_gray.resize((width, b_scaled_h), Image.Resampling.BILINEAR)
    sv, sn, sstd = _ncc_vector(small_gray, (width, s_scaled_h))
    if sstd < 6.0 or sn < 1e-6:
        return 0.0, 0, bh

    b_vals = list(b_img.getdata())
    win_len = width * s_scaled_h
    best_score = -1.0
    best_y = 0

    for y in range(0, b_scaled_h - s_scaled_h + 1, max(1, stride)):
        chunk = b_vals[y * width : y * width + win_len]
        mean = sum(chunk) / win_len
        centered = [v - mean for v in chunk]
        norm = math.sqrt(sum(c * c for c in centered))
        if norm < 1e-6 or (norm / math.sqrt(win_len)) < 6.0:
            continue
        score = sum(a * b for a, b in zip(sv, centered)) / (sn * norm)
        if score > best_score:
            best_score = score
            best_y = y

    y0 = int(round(best_y * (bh / b_scaled_h)))
    y1 = int(round((best_y + s_scaled_h) * (bh / b_scaled_h)))
    y0 = max(0, min(bh - 1, y0))
    y1 = max(y0 + 1, min(bh, y1))
    return best_score, y0, y1


class MangaPageMatcher:
    """Namuna sahifa/skrinshotni manga sahifalari bilan ko'p bosqichli aniq taqqoslaydi."""

    def __init__(self, target_img_path: str):
        with Image.open(target_img_path) as raw:
            base = ImageOps.exif_transpose(raw)
            self.raw_gray = _resize_max_width(base.convert("L"), 480)
            trimmed = _trim_uniform_borders(base)
            self.trim_gray = _resize_max_width(trimmed.convert("L"), 480)

        self.raw_ratio = self.raw_gray.width / max(1, self.raw_gray.height)
        self.trim_ratio = self.trim_gray.width / max(1, self.trim_gray.height)

        self.v32_raw, self.n32_raw, self.std32_raw = _ncc_vector(self.raw_gray, (32, 32))
        self.v32_trim, self.n32_trim, self.std32_trim = _ncc_vector(self.trim_gray, (32, 32))
        self.v64_raw, self.n64_raw, _ = _ncc_vector(self.raw_gray, (64, 64))
        self.v64_trim, self.n64_trim, _ = _ncc_vector(self.trim_gray, (64, 64))

        self.dh_raw = _dhash_256(self.raw_gray, 16)
        self.dh_trim = _dhash_256(self.trim_gray, 16)

    def _verify_direct(
        self,
        p_gray: Image.Image,
        t_v32: List[float],
        t_n32: float,
        t_v64: List[float],
        t_n64: float,
        t_dh: int,
        t_ratio: float,
    ) -> bool:
        p_ratio = p_gray.width / max(1, p_gray.height)
        if max(p_ratio / max(1e-6, t_ratio), t_ratio / max(1e-6, p_ratio)) > 1.38:
            return False

        pv32, pn32, pstd32 = _ncc_vector(p_gray, (32, 32))
        if pstd32 < 4.0 and self.std32_trim > 8.0:
            return False
        if _ncc_score(t_v32, t_n32, pv32, pn32) < 0.76:
            return False

        pv64, pn64, _ = _ncc_vector(p_gray, (64, 64))
        s64 = _ncc_score(t_v64, t_n64, pv64, pn64)
        dist = bin(t_dh ^ _dhash_256(p_gray, 16)).count("1")

        if s64 >= 0.94:
            return True
        if s64 >= 0.89 and dist <= 40:
            return True
        if s64 >= 0.83 and dist <= 22:
            return True
        return False

    def match_page(self, page_img: Image.Image) -> Optional[Tuple[int, int]]:
        """Mos kelsa original page_img balandligi bo'yicha (y0, y1) qaytaradi, aks holda None."""
        orig_h = page_img.height
        p_raw = _resize_max_width(ImageOps.exif_transpose(page_img).convert("L"), 480)
        p_trim, p_trim_top = _trim_uniform_borders_with_top(p_raw)

        # 1. To'g'ridan-to'g'ri to'liq sahifa taqqoslash (asl va kesilgan variantlarda)
        if self._verify_direct(
            p_raw, self.v32_raw, self.n32_raw, self.v64_raw, self.n64_raw, self.dh_raw, self.raw_ratio
        ) or self._verify_direct(
            p_trim, self.v32_trim, self.n32_trim, self.v64_trim, self.n64_trim, self.dh_trim, self.trim_ratio
        ):
            return (0, orig_h)

        p_raw_ratio = p_raw.width / max(1, p_raw.height)
        p_trim_ratio = p_trim.width / max(1, p_trim.height)

        # 2. Uzun webtoon/manga sahifasi ichida kesilgan skrinshotni qidirish
        if (1.0 / max(1e-6, p_raw_ratio)) >= 1.15 * (1.0 / max(1e-6, self.trim_ratio)):
            # Ham asl kenglikdagi (hoshiyali), ham hoshiyasi kesilgan juftliklarni tekshiramiz
            for cand_big, cand_top, cand_small, cand_dh in (
                (p_raw, 0, self.raw_gray, self.dh_raw),
                (p_trim, p_trim_top, self.trim_gray, self.dh_trim),
                (p_raw, 0, self.trim_gray, self.dh_trim),
            ):
                b_ratio = cand_big.width / max(1, cand_big.height)
                s_ratio = cand_small.width / max(1, cand_small.height)
                if (1.0 / max(1e-6, b_ratio)) < 1.12 * (1.0 / max(1e-6, s_ratio)):
                    continue
                coarse_s, _, _ = _slide_ncc(cand_big, cand_small, width=32, stride=2)
                if coarse_s >= 0.72:
                    fine_s, y0_s, y1_s = _slide_ncc(cand_big, cand_small, width=64, stride=1)
                    if fine_s >= 0.87:
                        crop = cand_big.crop((0, y0_s, cand_big.width, y1_s))
                        dist = bin(cand_dh ^ _dhash_256(crop, 16)).count("1")
                        if fine_s >= 0.93 or dist <= 34:
                            scale_y = orig_h / max(1, p_raw.height)
                            return (
                                max(0, int(round((cand_top + y0_s) * scale_y))),
                                min(orig_h, int(round((cand_top + y1_s) * scale_y))),
                            )

        # 3. Telefon skrinshoti (tepa/pastki status panel va qora hoshiyali) ichidan sahifani topish
        if (1.0 / max(1e-6, self.raw_ratio)) >= 1.15 * (1.0 / max(1e-6, p_raw_ratio)):
            for cand_page in (p_raw, p_trim):
                cand_ratio = cand_page.width / max(1, cand_page.height)
                if (1.0 / max(1e-6, self.raw_ratio)) < 1.12 * (1.0 / max(1e-6, cand_ratio)):
                    continue
                coarse_s, _, _ = _slide_ncc(self.raw_gray, cand_page, width=32, stride=2)
                if coarse_s >= 0.74:
                    fine_s, ty0, ty1 = _slide_ncc(self.raw_gray, cand_page, width=64, stride=1)
                    if fine_s >= 0.87:
                        tcrop = self.raw_gray.crop((0, ty0, self.raw_gray.width, ty1))
                        dist = bin(_dhash_256(cand_page, 16) ^ _dhash_256(tcrop, 16)).count("1")
                        if fine_s >= 0.93 or dist <= 34:
                            return (0, orig_h)

        return None


def clean_pdf_pages(input_path: str, output_path: str, target_img_path: str) -> Tuple[int, int]:
    """PDF ichidan namuna rasmga mos sahifalarni o'chiradi. Qaytadi: (o'chirilgan_soni, jami_sahifa)."""
    doc = None
    try:
        matcher = MangaPageMatcher(target_img_path)
        doc = fitz.open(input_path)
        total_pages = len(doc)
        if doc.is_encrypted or total_pages == 0:
            doc.close()
            doc = None
            shutil.copyfile(input_path, output_path)
            return 0, total_pages

        removed_indices: List[int] = []
        for idx in range(total_pages):
            page = doc[idx]
            pw = max(1.0, page.rect.width)
            ph = max(1.0, page.rect.height)
            scale = min(1.0, 480.0 / pw, 2400.0 / ph)
            scale = max(0.05, scale)

            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            pimg = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            pix = None

            if matcher.match_page(pimg) is not None:
                removed_indices.append(idx)

            if (idx + 1) % 25 == 0:
                try:
                    fitz.TOOLS.store_shrink(100)
                except Exception:
                    pass

        if not removed_indices:
            doc.close()
            doc = None
            shutil.copyfile(input_path, output_path)
            return 0, total_pages

        if len(removed_indices) >= total_pages:
            doc.close()
            doc = None
            shutil.copyfile(input_path, output_path)
            return -1, total_pages

        doc.delete_pages(removed_indices)
        doc.save(output_path, garbage=1, deflate=False)
        doc.close()
        doc = None
        return len(removed_indices), total_pages
    except Exception as err:
        logging.warning(f"clean_pdf_pages error: {err}")
        shutil.copyfile(input_path, output_path)
        return 0, 0
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        try:
            fitz.TOOLS.store_shrink(100)
        except Exception:
            pass
        gc.collect()


def clean_archive_pages(input_path: str, output_path: str, target_img_path: str) -> Tuple[int, int]:
    """ZIP/CBZ ichidan mos sahifalarni oqimli tarzda o'chiradi. Qaytadi: (o'chirilgan_soni, jami_rasmlar)."""
    image_exts = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
    try:
        matcher = MangaPageMatcher(target_img_path)
        matched_names = set()
        total_images = 0

        with zipfile.ZipFile(input_path, "r") as z_in:
            for item in z_in.infolist():
                if item.is_dir() or item.filename.endswith("/"):
                    continue
                if Path(item.filename).suffix.lower() in image_exts:
                    total_images += 1
                    try:
                        with z_in.open(item, "r") as f:
                            img_bytes = f.read()
                        with Image.open(io.BytesIO(img_bytes)) as simg:
                            if matcher.match_page(simg) is not None:
                                matched_names.add(item.filename)
                    except Exception:
                        pass

            if not matched_names:
                shutil.copyfile(input_path, output_path)
                return 0, total_images

            if total_images > 0 and len(matched_names) >= total_images:
                shutil.copyfile(input_path, output_path)
                return -1, total_images

            with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z_out:
                for item in z_in.infolist():
                    if item.is_dir() or item.filename.endswith("/"):
                        continue
                    if item.filename in matched_names:
                        continue
                    out_info = zipfile.ZipInfo(item.filename, date_time=item.date_time)
                    out_info.compress_type = zipfile.ZIP_STORED
                    out_info.external_attr = item.external_attr
                    with z_in.open(item, "r") as src, z_out.open(out_info, "w", force_zip64=True) as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)

        return len(matched_names), total_images
    except Exception as err:
        logging.warning(f"clean_archive_pages error: {err}")
        shutil.copyfile(input_path, output_path)
        return 0, 0
    finally:
        gc.collect()


def clean_single_image(input_path: str, output_path: str, target_img_path: str) -> Tuple[int, Optional[str]]:
    """Uzun webtoon rasmining ichidan mos qismni kesib olib tashlaydi. Qaytadi: (o'chirilgan_soni, yangi_ext)."""
    new_ext: Optional[str] = None
    try:
        matcher = MangaPageMatcher(target_img_path)
        with Image.open(input_path) as raw:
            base = ImageOps.exif_transpose(raw)
            w, h = base.size
            band = matcher.match_page(base)
            if band is None:
                shutil.copyfile(input_path, output_path)
                return 0, None

            y0, y1 = band
            cut_h = y1 - y0
            # Agar butun rasm o'zi to'liq mos kelsa, bo'sh rasm qilmasdan aslini qaytaramiz
            if cut_h >= int(h * 0.90) or (h - cut_h) < 32:
                shutil.copyfile(input_path, output_path)
                return -1, None

            new_h = h - cut_h
            ext = Path(output_path).suffix.lower()
            keep_alpha = ext in (".png", ".webp") and ("A" in base.getbands())
            mode = "RGBA" if keep_alpha else "RGB"
            work = base.convert(mode)
            stitched = Image.new(mode, (w, new_h))
            if y0 > 0:
                stitched.paste(work.crop((0, 0, w, y0)), (0, 0))
            if y1 < h:
                stitched.paste(work.crop((0, y1, w, h)), (0, y0))

            if ext in (".jpg", ".jpeg") and max(stitched.size) > 65000:
                output_path = str(Path(output_path).with_suffix(".png"))
                new_ext = ".png"
                stitched.save(output_path, "PNG")
            elif ext in (".jpg", ".jpeg"):
                stitched.save(output_path, "JPEG", quality=92, optimize=True)
            elif ext == ".webp":
                stitched.save(output_path, "WEBP", quality=92)
            else:
                stitched.save(output_path)
        return 1, new_ext
    except Exception as err:
        logging.warning(f"clean_single_image error: {err}")
        shutil.copyfile(input_path, output_path)
        return 0, None
    finally:
        gc.collect()


# =====================================================================
# QAT'IY 1-BY-1 KETMA-KETLIK YUKLASH TIZIMI (WORKER)
# =====================================================================

async def edit_status(bot: Bot, chat_id: int, message_id: int, text: str):
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, parse_mode="HTML")
    except Exception:
        try:
            clean = text.replace("<b>", "").replace("</b>", "").replace("<code>", "").replace("</code>", "").replace("<i>", "").replace("</i>", "")
            await bot.edit_message_text(clean, chat_id=chat_id, message_id=message_id)
        except Exception:
            pass


USER_BATCHES: Dict[Tuple[int, str], Dict[str, Any]] = {}


def sanitize_filename(filename: Optional[str], fallback: str = "file.bin") -> str:
    name = Path(filename or fallback).name.strip()
    if not name or name in (".", ".."):
        return fallback
    return name


def format_mb(size_bytes: int) -> str:
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def extract_file_data(message: Message):
    if message.document:
        filename = sanitize_filename(message.document.file_name, f"file_{message.message_id}.bin")
        file_id = message.document.file_id
        file_ext = Path(filename).suffix.lower()
        file_size = int(message.document.file_size or 0)
        return ("doc", filename, file_id, file_ext, message.message_id, file_size)
    elif message.photo:
        filename = f"photo_{message.message_id}.jpg"
        best_photo = message.photo[-1]
        file_id = best_photo.file_id
        file_size = int(best_photo.file_size or 0)
        return ("photo", filename, file_id, ".jpg", message.message_id, file_size)
    return None


async def get_file_with_retry(bot: Bot, file_id: str, attempts: int = 3):
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            return await bot.get_file(file_id, request_timeout=3600)
        except Exception as err:
            last_err = err
            err_low = str(err).lower()
            if "file is too big" in err_low or "wrong file_id" in err_low:
                raise
            if attempt < attempts:
                await asyncio.sleep(3 * attempt)
    raise last_err


async def download_file_resilient(
    bot: Bot,
    file_path: str,
    dest_path: str,
    expected_size: int = 0,
    progress_cb=None,
) -> None:
    """Katta fayllarni uzilishlarsiz, Range-resume va progress bilan yuklab oladi."""
    if bot.session.api.is_local:
        await bot.download_file(file_path, dest_path, timeout=3600, chunk_size=1024 * 1024)
        return

    url = bot.session.api.file_url(bot.token, file_path)
    session = await bot.session.create_session()
    chunk_size = 1024 * 1024  # 1 MB
    max_attempts = 5
    last_err = None

    for attempt in range(1, max_attempts + 1):
        downloaded = os.path.getsize(dest_path) if os.path.exists(dest_path) else 0
        if expected_size > 0 and downloaded == expected_size:
            return
        if expected_size > 0 and downloaded > expected_size:
            try:
                os.remove(dest_path)
            except Exception:
                pass
            downloaded = 0

        headers: Dict[str, str] = {}
        if downloaded > 0:
            headers["Range"] = f"bytes={downloaded}-"

        timeout = aiohttp.ClientTimeout(total=3600, connect=30, sock_read=300)
        try:
            async with session.get(url, headers=headers, timeout=timeout) as resp:
                if resp.status == 416 and downloaded > 0:
                    return
                if resp.status not in (200, 206):
                    body = await resp.text()
                    raise RuntimeError(f"HTTP {resp.status}: {body[:200]}")

                if resp.status == 200:
                    # Server Range ni qo'llamasa yoki 0 dan boshlasa, qaytadan yozamiz
                    mode = "wb"
                    downloaded = 0
                    total_size = int(resp.headers.get("Content-Length") or expected_size or 0)
                else:
                    mode = "ab"
                    content_range = resp.headers.get("Content-Range", "")
                    if "/" in content_range:
                        try:
                            total_size = int(content_range.rsplit("/", 1)[1])
                        except Exception:
                            total_size = expected_size
                    else:
                        rem = int(resp.headers.get("Content-Length") or 0)
                        total_size = downloaded + rem if rem > 0 else expected_size

                last_report = time.monotonic()
                with open(dest_path, mode) as f:
                    async for chunk in resp.content.iter_chunked(chunk_size):
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        now_m = time.monotonic()
                        if progress_cb and (now_m - last_report >= 5.0):
                            last_report = now_m
                            await progress_cb(downloaded, total_size)

                if total_size > 0 and downloaded < total_size:
                    raise aiohttp.ClientPayloadError(
                        f"Incomplete download: {downloaded}/{total_size} bytes"
                    )
                return
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, RuntimeError) as err:
            last_err = err
            logging.warning(f"Download attempt {attempt}/{max_attempts} failed: {err}")
            if attempt < max_attempts:
                await asyncio.sleep(min(15, 2 * attempt))

    raise last_err


async def send_file_resilient(
    bot: Bot,
    chat_id: int,
    f_type: str,
    output_path: str,
    filename: str,
    caption_html: str,
    caption_plain: str,
    thumb_path: Optional[str] = None,
) -> None:
    """Katta fayllarni 1 MB bo'laklarda va tarmoq xatolarida qayta urinish bilan yuboradi."""
    size_bytes = os.path.getsize(output_path) if os.path.exists(output_path) else 0
    max_upload_bytes = (2000 if USING_LOCAL_API else 50) * 1024 * 1024
    if size_bytes > max_upload_bytes:
        limit_mb = 2000 if USING_LOCAL_API else 50
        raise ValueError(
            f"Fayl hajmi ({format_mb(size_bytes)}) faol Telegram API limiti ({limit_mb} MB) dan katta."
        )

    max_attempts = 3
    last_err = None
    for attempt in range(1, max_attempts + 1):
        fs_input = FSInputFile(output_path, filename=filename, chunk_size=1024 * 1024)
        thumb_input = FSInputFile(thumb_path) if thumb_path and os.path.exists(thumb_path) else None
        try:
            if f_type == "photo":
                try:
                    await bot.send_photo(
                        chat_id,
                        photo=fs_input,
                        caption=caption_html,
                        parse_mode="HTML",
                        request_timeout=3600,
                    )
                except Exception as html_err:
                    if "parse" in str(html_err).lower() or "entities" in str(html_err).lower():
                        await bot.send_photo(
                            chat_id,
                            photo=FSInputFile(output_path, filename=filename, chunk_size=1024 * 1024),
                            caption=caption_plain,
                            request_timeout=3600,
                        )
                    else:
                        raise
            else:
                try:
                    await bot.send_document(
                        chat_id,
                        document=fs_input,
                        thumbnail=thumb_input,
                        caption=caption_html,
                        parse_mode="HTML",
                        request_timeout=3600,
                    )
                except Exception as html_err:
                    if "parse" in str(html_err).lower() or "entities" in str(html_err).lower():
                        await bot.send_document(
                            chat_id,
                            document=FSInputFile(output_path, filename=filename, chunk_size=1024 * 1024),
                            thumbnail=FSInputFile(thumb_path) if thumb_path and os.path.exists(thumb_path) else None,
                            caption=caption_plain,
                            request_timeout=3600,
                        )
                    else:
                        raise
            return
        except Exception as err:
            last_err = err
            err_str = str(err).lower()
            if "request entity too large" in err_str or "wrong file" in err_str:
                raise
            logging.warning(f"Upload attempt {attempt}/{max_attempts} failed: {err}")
            if attempt < max_attempts:
                await asyncio.sleep(4 * attempt)
    raise last_err


async def handle_user_batch_timer(batch_key: Tuple[int, str], bot: Bot):
    """Oxirgi fayl kelganidan so'ng 2 sekund kutadi va Telegram message_id bo'yicha qat'iy tartiblab navbatga qo'shadi."""
    chat_id, _mode = batch_key
    await asyncio.sleep(0.3)
    batch = USER_BATCHES.get(batch_key)
    if not batch or not batch.get("messages"):
        return

    if not batch.get("status_msg"):
        try:
            cnt = len(batch["messages"])
            batch["status_msg"] = await bot.send_message(
                chat_id,
                f"⏳ <b>Fayllar qabul qilinmoqda ({cnt} ta)...</b>",
                parse_mode="HTML"
            )
        except Exception as e:
            logging.warning(f"Status xabar yuborishda xatolik: {e}")

    last_count = len(batch["messages"])
    while True:
        await asyncio.sleep(0.5)
        batch = USER_BATCHES.get(batch_key)
        if not batch:
            return

        elapsed = time.time() - batch["last_received"]
        current_count = len(batch["messages"])

        if current_count != last_count and batch.get("status_msg"):
            last_count = current_count
            try:
                await bot.edit_message_text(
                    f"⏳ <b>Fayllar qabul qilinmoqda ({current_count} ta)...</b>",
                    chat_id=chat_id,
                    message_id=batch["status_msg"].message_id,
                    parse_mode="HTML"
                )
            except Exception:
                pass

        if elapsed >= 2.0:
            break

    batch = USER_BATCHES.pop(batch_key, None)
    if not batch:
        return

    messages: List[Message] = batch["messages"]
    active_logo = batch["active_logo"]
    status_msg = batch.get("status_msg")

    # Qat'iy ravishda Telegram message_id bo'yicha tartiblash
    messages.sort(key=lambda m: m.message_id)

    files_data = []
    seen_ids = set()
    for m in messages:
        if m.message_id not in seen_ids:
            seen_ids.add(m.message_id)
            fdata = extract_file_data(m)
            if fdata:
                files_data.append(fdata)

    if not files_data:
        if status_msg:
            try:
                await bot.delete_message(chat_id, status_msg.message_id)
            except Exception:
                pass
        return

    queue_size = task_queue.qsize()
    if status_msg:
        try:
            await bot.edit_message_text(
                f"⏳ <b>Barcha fayllar qabul qilindi ({len(files_data)} ta fayl tartib bilan).</b>\nNavbatga qo'shildi (Oldinda {queue_size} ta vazifa bor)...",
                chat_id=chat_id,
                message_id=status_msg.message_id,
                parse_mode="HTML"
            )
        except Exception:
            pass

    await task_queue.put({
        "type": "album",
        "chat_id": chat_id,
        "active_logo": active_logo,
        "task_mode": batch.get("task_mode", "logo"),
        "files": files_data,
        "status_msg": status_msg
    })


async def queue_worker_loop(bot: Bot):
    while True:
        task = await task_queue.get()
        if task is None:
            break

        if isinstance(task, tuple):
            user_chat_id, user_msg_id, active_logo, file_name, status_msg, file_id = task
            task = {
                "type": "album",
                "chat_id": user_chat_id,
                "active_logo": active_logo,
                "task_mode": "logo",
                "files": [("doc", sanitize_filename(file_name), file_id, Path(file_name).suffix.lower(), user_msg_id, 0)],
                "status_msg": status_msg
            }

        if isinstance(task, dict) and task.get("type") == "album":
            chat_id = task["chat_id"]
            active_logo = task["active_logo"]
            files = task["files"]
            status_msg = task.get("status_msg")

            job_id = uuid.uuid4().hex[:8]
            temp_dir = Path(f"/tmp/job_{job_id}")
            temp_dir.mkdir(parents=True, exist_ok=True)

            try:
                total_files = len(files)
                for idx, item_tuple in enumerate(files, 1):
                    if len(item_tuple) == 6:
                        f_type, filename, file_id, file_ext, msg_id, file_size = item_tuple
                    else:
                        f_type, filename, file_id, file_ext, msg_id = item_tuple
                        file_size = 0

                    filename = sanitize_filename(filename)
                    item_dir = temp_dir / f"item_{idx}"
                    item_dir.mkdir(parents=True, exist_ok=True)
                    safe_fn = html.escape(filename)
                    prefix = f"({idx}/{total_files})" if total_files > 1 else ""

                    try:
                        # 0. Hajm chegarasini oldindan tekshirish
                        max_dl_mb = 2000 if USING_LOCAL_API else 20
                        if file_size > max_dl_mb * 1024 * 1024:
                            raise ValueError(
                                f"Fayl hajmi ({format_mb(file_size)}) faol API yuklash limitidan ({max_dl_mb} MB) katta."
                            )

                        size_hint = f" ({format_mb(file_size)})" if file_size > 0 else ""

                        # 1. Telegram serveridan faylni tayyorlash (getFile)
                        if status_msg:
                            await edit_status(
                                bot,
                                chat_id,
                                status_msg.message_id,
                                f"📥 <b>Telegram serveridan olinmoqda {prefix}:</b>\n<code>{safe_fn}</code>{size_hint}"
                            )

                        input_path = str(item_dir / f"in_{filename}")
                        tg_file = await get_file_with_retry(bot, file_id, attempts=3)
                        expected_sz = int(getattr(tg_file, "file_size", 0) or file_size or 0)

                        # 2. Faylni uzilishlarsiz yuklab olish
                        async def on_dl_progress(dl_bytes: int, total_bytes: int):
                            if not status_msg:
                                return
                            if total_bytes > 0:
                                pct = min(100, int(dl_bytes * 100 / total_bytes))
                                prog_str = f"{pct}% ({format_mb(dl_bytes)} / {format_mb(total_bytes)})"
                            else:
                                prog_str = format_mb(dl_bytes)
                            await edit_status(
                                bot,
                                chat_id,
                                status_msg.message_id,
                                f"📥 <b>Yuklab olinmoqda {prefix}:</b>\n<code>{safe_fn}</code>\n📊 {prog_str}"
                            )

                        await download_file_resilient(
                            bot,
                            tg_file.file_path,
                            input_path,
                            expected_size=expected_sz,
                            progress_cb=on_dl_progress,
                        )

                        # 3. Qayta ishlash (alohida thread ichida - event loop va /health bloklanmaydi!)
                        if status_msg:
                            await edit_status(
                                bot,
                                chat_id,
                                status_msg.message_id,
                                f"⚙️ <b>Qayta ishlanmoqda {prefix}:</b>\n<code>{safe_fn}</code>{size_hint}"
                            )

                        output_path = str(item_dir / f"out_{filename}")
                        thumb_path = str(item_dir / f"thumb_{idx}.jpg")
                        has_thumb = False

                        task_mode = task.get("task_mode", "logo")
                        send_filename = filename
                        extra_info = ""

                        if task_mode == "cleaner":
                            user_thumb_logo = get_user_saved_logo(chat_id)
                            if user_thumb_logo and os.path.exists(user_thumb_logo):
                                await asyncio.to_thread(make_telegram_thumbnail, user_thumb_logo, thumb_path)
                                has_thumb = True

                            if file_ext == ".pdf":
                                del_count, _total_p = await asyncio.to_thread(
                                    clean_pdf_pages, input_path, output_path, active_logo
                                )
                                if del_count > 0:
                                    extra_info = f"\n🗑️ O'chirilgan sahifalar: <b>{del_count} ta</b>"
                                elif del_count == -1:
                                    extra_info = "\n⚠️ Barcha sahifalar mos kelgani uchun fayl o'zgartirilmadi."
                                else:
                                    extra_info = "\n🔍 Mos sahifa topilmadi (o'zgarishsiz)."
                            elif file_ext in (".zip", ".cbz"):
                                del_count, _total_i = await asyncio.to_thread(
                                    clean_archive_pages, input_path, output_path, active_logo
                                )
                                if del_count > 0:
                                    extra_info = f"\n🗑️ O'chirilgan sahifalar: <b>{del_count} ta</b>"
                                elif del_count == -1:
                                    extra_info = "\n⚠️ Barcha sahifalar mos kelgani uchun arxiv o'zgartirilmadi."
                                else:
                                    extra_info = "\n🔍 Mos sahifa topilmadi (o'zgarishsiz)."
                            elif file_ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
                                del_count, new_ext = await asyncio.to_thread(
                                    clean_single_image, input_path, output_path, active_logo
                                )
                                if new_ext:
                                    output_path = str(Path(output_path).with_suffix(new_ext))
                                    send_filename = str(Path(filename).with_suffix(new_ext))
                                if del_count > 0:
                                    extra_info = "\n🗑️ Mos qism olib tashlandi."
                                elif del_count == -1:
                                    extra_info = "\n⚠️ Butun rasm mos kelgani uchun o'zgartirilmadi."
                                else:
                                    extra_info = "\n🔍 Mos qism topilmadi (o'zgarishsiz)."
                            else:
                                await asyncio.to_thread(shutil.copyfile, input_path, output_path)
                                extra_info = "\nℹ️ Qo'llab-quvvatlanmaydigan format (o'zgarishsiz)."
                        else:
                            if active_logo and os.path.exists(active_logo):
                                await asyncio.to_thread(make_telegram_thumbnail, active_logo, thumb_path)
                                has_thumb = True

                            if file_ext == ".pdf":
                                await asyncio.to_thread(process_pdf_file, input_path, output_path, active_logo)
                            elif file_ext in (".zip", ".cbz"):
                                await asyncio.to_thread(process_archive_file, input_path, output_path, active_logo)
                            elif file_ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
                                output_path, new_ext = await asyncio.to_thread(
                                    process_image_file, input_path, output_path, active_logo
                                )
                                if new_ext:
                                    send_filename = str(Path(filename).with_suffix(new_ext))
                            else:
                                await asyncio.to_thread(shutil.copyfile, input_path, output_path)

                        # Disk joyini darhol bo'shatish (yuklash paytida faqat output_path qoladi)
                        if os.path.exists(output_path) and os.path.getsize(output_path) > 0 and os.path.exists(input_path):
                            try:
                                os.remove(input_path)
                            except Exception:
                                pass

                        log_processed_file(chat_id, send_filename, file_ext)

                        # 4. Foydalanuvchiga bittadan (1-by-1) yuborish
                        out_sz = os.path.getsize(output_path) if os.path.exists(output_path) else 0
                        if status_msg:
                            await edit_status(
                                bot,
                                chat_id,
                                status_msg.message_id,
                                f"📤 <b>Telegramga yuborilmoqda {prefix}:</b>\n<code>{html.escape(send_filename)}</code> ({format_mb(out_sz)})"
                            )

                        safe_send_fn = html.escape(send_filename)
                        caption_html = (
                            f"✅ <b>Tayyor ({idx}/{total_files}):</b> <code>{safe_send_fn}</code>{extra_info}"
                            if total_files > 1
                            else f"✅ <b>Tayyor:</b> <code>{safe_send_fn}</code>{extra_info}"
                        )
                        caption_plain = (
                            f"✅ Tayyor ({idx}/{total_files}): {send_filename}"
                            if total_files > 1
                            else f"✅ Tayyor: {send_filename}"
                        )

                        await send_file_resilient(
                            bot=bot,
                            chat_id=chat_id,
                            f_type=f_type,
                            output_path=output_path,
                            filename=send_filename,
                            caption_html=caption_html,
                            caption_plain=caption_plain,
                            thumb_path=thumb_path if has_thumb else None,
                        )

                        await asyncio.sleep(0.5)

                    except Exception as item_err:
                        logging.exception(f"Error processing item {filename}: {item_err}")
                        err_text = str(item_err) if str(item_err).strip() else type(item_err).__name__
                        try:
                            await bot.send_message(
                                chat_id,
                                f"❌ <b>Xatolik ({idx}/{total_files}):</b> <code>{safe_fn}</code>\n<i>{html.escape(err_text)}</i>",
                                parse_mode="HTML"
                            )
                        except Exception:
                            try:
                                await bot.send_message(
                                    chat_id,
                                    f"❌ Xatolik ({idx}/{total_files}): {filename}\n{err_text}"
                                )
                            except Exception:
                                pass
                    finally:
                        if item_dir.exists():
                            shutil.rmtree(item_dir, ignore_errors=True)
                        gc.collect()

                if status_msg:
                    try:
                        await bot.delete_message(chat_id, status_msg.message_id)
                    except Exception:
                        try:
                            await bot.edit_message_text(
                                f"✅ Barcha fayllar ({total_files} ta) muvaffaqiyatli tayyorlandi!",
                                chat_id=chat_id,
                                message_id=status_msg.message_id
                            )
                        except Exception:
                            pass
            except Exception as e:
                logging.exception(f"Error processing task: {e}")
                err_msg = str(e) if str(e).strip() else type(e).__name__
                if status_msg:
                    await edit_status(bot, chat_id, status_msg.message_id, f"❌ <b>Umumiy xatolik:</b> <code>{html.escape(err_msg)}</code>")
            finally:
                if temp_dir.exists():
                    shutil.rmtree(temp_dir, ignore_errors=True)
                task_queue.task_done()
                gc.collect()
                await asyncio.sleep(0.5)


# =====================================================================
# ASOSIY MENYU VA START HANDLERS (Barcha holatlardan ishlaydi)
# =====================================================================
@router.message(StateFilter("*"), CommandStart())
@router.message(StateFilter("*"), F.text.in_(["🔙 Asosiy menyu", "🔙 Bekor qilish (Asosiy menyuga qaytish)"]))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    USER_BATCHES.pop((message.chat.id, "logo"), None)
    USER_BATCHES.pop((message.chat.id, "cleaner"), None)
    user = message.from_user
    saved_logo = get_user_saved_logo(user.id)
    logo_status = "✅ O'rnatilgan" if saved_logo else "❌ O'rnatilmagan"

    limit_status = "🚀 2000 MB (Local Bot API)" if USING_LOCAL_API else "📦 20/50 MB (Standart API)"

    text = (
        f"👋 <b>Assalomu alaykum, {html.escape(user.first_name or '')}!</b>\n\n"
        f"🤖 <b>LogoBot boshqaruv paneliga xush kelibsiz.</b>\n\n"
        f"📌 <b>Holat:</b>\n"
        f"• Sizning ID: <code>{user.id}</code> (Admin)\n"
        f"• Doimiy logotip: <b>{logo_status}</b>\n"
        f"• Maksimal fayl hajmi: <b>{limit_status}</b>\n\n"
        f"👇 <i>Fayllarga logotip qo'yish uchun quyidagi tugmani bosing:</i>"
    )
    await message.answer(text, parse_mode="HTML", reply_markup=main_menu_kb())


@router.message(StateFilter("*"), F.text == "📁 File logo qo'yish")
async def cmd_file_logo_start(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    saved_logo = get_user_saved_logo(user_id)
    has_saved = bool(saved_logo and os.path.exists(saved_logo))

    text = "🖌️ <b>Fayllarga qaysi logotipni qo'ymoqchisiz?</b>\n\nTanlang:"
    await message.answer(text, parse_mode="HTML", reply_markup=logo_choice_kb(has_saved))


@router.message(StateFilter("*"), F.text == "🗑️ Keraksiz sahifani o'chirish")
async def cmd_cleaner_start(message: Message, state: FSMContext):
    await state.clear()
    USER_BATCHES.pop((message.chat.id, "cleaner"), None)
    await state.set_state(BotStates.waiting_for_cleaner_target)
    text = (
        "🗑️ <b>Keraksiz sahifani o'chirish bo'limi</b>\n\n"
        "📸 <b>Manga ichidan o'chirmoqchi bo'lgan sahifaning rasmini yoki skrinshotini yuboring:</b>\n\n"
        "<i>Bot rasm ichidagi sahifani (hatto telefon skrinshoti yoki kesilgan bo'lak bo'lsa ham) "
        "manga fayllari (PDF, ZIP, CBZ) ichidan aniq topib o'chiradi va tozalangan faylni qayta yuboradi.</i>"
    )
    await message.answer(text, parse_mode="HTML", reply_markup=cancel_to_main_kb())


@router.message(StateFilter("*"), F.text == "🖼️ Doimiy logotip")
async def cmd_saved_logo_menu(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    saved_logo = get_user_saved_logo(user_id)

    if saved_logo and os.path.exists(saved_logo):
        await message.answer_photo(
            photo=FSInputFile(saved_logo),
            caption="✅ <b>Sizning saqlangan doimiy logotipingiz.</b>\n\nFaylga logo qo'yishda har safar rasm yubormasdan, shu logotipdan foydalanishingiz mumkin.",
            parse_mode="HTML",
            reply_markup=saved_logo_menu_kb(has_saved_logo=True)
        )
    else:
        await message.answer(
            "ℹ️ <b>Sizda hali doimiy logotip saqlanmagan.</b>\nLogotip saqlash uchun quyidagi tugmani bosing:",
            parse_mode="HTML",
            reply_markup=saved_logo_menu_kb(has_saved_logo=False)
        )


@router.message(StateFilter("*"), F.text == "👥 Adminlar")
async def cmd_admins_menu(message: Message, state: FSMContext):
    await state.clear()
    admins = get_admins()
    admin_list_text = ""
    for idx, adm in enumerate(admins, 1):
        uname = f"@{adm['username']}" if adm.get('username') else "username yo'q"
        name = adm.get('full_name') or "Admin"
        admin_list_text += f"{idx}. <b>{name}</b> — <code>{adm['user_id']}</code> ({uname})\n"
    text = f"👥 <b>Barcha adminlar ro'yxati ({len(admins)} ta):</b>\n\n{admin_list_text}\n👇 <i>Admin qo'shish yoki o'chirish uchun quyidagi tugmalardan foydalaning:</i>"
    await message.answer(text, parse_mode="HTML", reply_markup=admin_panel_kb())


# =====================================================================
# FILE LOGO QO'YISH BOSQICHI
# =====================================================================


@router.callback_query(F.data == "choice_saved_logo")
async def cb_choice_saved_logo(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    saved_logo = get_user_saved_logo(user_id)

    if not saved_logo or not os.path.exists(saved_logo):
        await callback.answer("⚠️ Saqlangan logotip topilmadi!", show_alert=True)
        return

    await state.update_data(active_logo=saved_logo)
    await state.set_state(BotStates.waiting_for_files)

    try:
        await callback.message.delete()
    except Exception:
        pass

    text = (
        "✅ <b>Saqlangan logotip tanlandi!</b>\n\n"
        "📤 <b>Endi fayllarni yuboring:</b>\n"
        "<i>(Fayllarni cheksiz miqdorda yuboraverishingiz mumkin. Bot ularni navbatma-navbat ishlashda davom etadi.)</i>\n\n"
        "Tugatish uchun pastdagi <b>«🔙 Bekor qilish»</b> tugmasini bosing."
    )
    await callback.message.answer(text, parse_mode="HTML", reply_markup=files_receiving_kb())
    await callback.answer()


@router.callback_query(F.data == "choice_new_logo")
async def cb_choice_new_logo(callback: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_for_new_logo)
    try:
        await callback.message.delete()
    except Exception:
        pass

    text = "📸 <b>Fayllarga qo'yiladigan yangi LOGOTIP rasmini (PNG / JPG) yuboring:</b>"
    await callback.message.answer(text, parse_mode="HTML", reply_markup=cancel_to_main_kb())
    await callback.answer()


@router.message(BotStates.waiting_for_new_logo)
async def handle_new_logo_uploaded(message: Message, state: FSMContext, bot: Bot):
    if not is_image_message(message):
        await message.answer("⚠️ Iltimos, faqat rasm (PNG / JPG) formatida logotip yuboring!")
        return
    try:
        user_id = message.from_user.id
        timestamp = int(time.time() * 1000)
        temp_logo_path = SAVED_LOGOS_DIR / f"temp_{user_id}_{timestamp}.png"

        file_id = message.photo[-1].file_id if message.photo else message.document.file_id
        tg_file = await get_file_with_retry(bot, file_id, attempts=3)
        await download_file_resilient(bot, tg_file.file_path, str(temp_logo_path))

        saved_logo = set_user_saved_logo(user_id, str(temp_logo_path))
        if temp_logo_path.exists():
            try:
                os.remove(temp_logo_path)
            except Exception:
                pass
        await state.update_data(active_logo=saved_logo)
        await state.set_state(BotStates.waiting_for_files)

        text = (
            "✅ <b>Yangi logotip qabul qilindi va saqlandi!</b>\n\n"
            "📤 <b>Endi fayllarni yuboring:</b>\n"
            "<i>(Fayllarni cheksiz miqdorda yuboraverishingiz mumkin. Bot ularni navbatma-navbat ishlashda davom etadi.)</i>\n\n"
            "Tugatish uchun pastdagi <b>«🔙 Bekor qilish»</b> tugmasini bosing."
        )
        await message.answer(text, parse_mode="HTML", reply_markup=files_receiving_kb())
    except Exception as e:
        await message.answer(f"❌ Logotipni yuklab olishda xatolik: {e}")


# =====================================================================
# DOIMIY LOGOTIP VA ADMINLAR CALLBACKS
# =====================================================================
@router.callback_query(F.data == "upload_permanent_logo")
async def cb_upload_permanent_logo(callback: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_for_permanent_logo)
    await callback.message.answer("📸 <b>Doimiy logotip sifatida saqlamoqchi bo'lgan RASMNI yuboring:</b>", parse_mode="HTML", reply_markup=cancel_to_main_kb())
    await callback.answer()

@router.callback_query(F.data == "del_saved_logo")
async def cb_del_saved_logo(callback: CallbackQuery):
    user_id = callback.from_user.id
    clear_user_saved_logo(user_id)
    try:
        if callback.message.photo:
            await callback.message.edit_caption(caption="🗑️ <b>Doimiy logotip o'chirildi!</b>", parse_mode="HTML")
        else:
            await callback.message.edit_text("🗑️ <b>Doimiy logotip o'chirildi!</b>", parse_mode="HTML")
    except Exception:
        pass
    await callback.answer("O'chirildi")

@router.message(BotStates.waiting_for_permanent_logo)
async def handle_save_permanent_logo(message: Message, state: FSMContext, bot: Bot):
    if not is_image_message(message):
        await message.answer("⚠️ Iltimos, faqat rasm (PNG / JPG) formatida logotip yuboring!")
        return
    try:
        user_id = message.from_user.id
        temp_path = SAVED_LOGOS_DIR / f"temp_upload_{user_id}.png"
        file_id = message.photo[-1].file_id if message.photo else message.document.file_id
        tg_file = await get_file_with_retry(bot, file_id, attempts=3)
        await download_file_resilient(bot, tg_file.file_path, str(temp_path))
        set_user_saved_logo(user_id, str(temp_path))
        if temp_path.exists():
            os.remove(temp_path)
        await state.clear()
        await message.answer("✅ <b>Doimiy logotip muvaffaqiyatli saqlandi!</b>", parse_mode="HTML", reply_markup=main_menu_kb())
    except Exception as e:
        await message.answer(f"❌ Doimiy logotipni saqlashda xatolik: {e}")


@router.callback_query(F.data.startswith("save_as_perm:"))
async def cb_save_as_perm(callback: CallbackQuery, state: FSMContext, bot: Bot):
    file_id = callback.data.split(":", 1)[1]
    try:
        user_id = callback.from_user.id
        temp_path = SAVED_LOGOS_DIR / f"temp_upload_{user_id}.png"
        tg_file = await get_file_with_retry(bot, file_id, attempts=3)
        await download_file_resilient(bot, tg_file.file_path, str(temp_path))
        set_user_saved_logo(user_id, str(temp_path))
        if temp_path.exists():
            os.remove(temp_path)
        await state.clear()
        await callback.message.edit_text("✅ <b>Doimiy logotip muvaffaqiyatli saqlandi!</b>", parse_mode="HTML")
    except Exception as e:
        await callback.message.edit_text(f"❌ Xatolik: {e}")
    await callback.answer()


@router.callback_query(F.data.startswith("save_as_curr:"))
async def cb_save_as_curr(callback: CallbackQuery, state: FSMContext, bot: Bot):
    file_id = callback.data.split(":", 1)[1]
    try:
        user_id = callback.from_user.id
        timestamp = int(time.time() * 1000)
        temp_logo_path = SAVED_LOGOS_DIR / f"temp_{user_id}_{timestamp}.png"
        tg_file = await get_file_with_retry(bot, file_id, attempts=3)
        await download_file_resilient(bot, tg_file.file_path, str(temp_logo_path))
        saved_logo = set_user_saved_logo(user_id, str(temp_logo_path))
        if temp_logo_path.exists():
            try:
                os.remove(temp_logo_path)
            except Exception:
                pass
        await state.update_data(active_logo=saved_logo)
        await state.set_state(BotStates.waiting_for_files)
        await callback.message.edit_text(
            "✅ <b>Logotip tanlandi!</b>\n\n📤 <b>Endi fayllarni yuboring:</b>",
            parse_mode="HTML"
        )
        await callback.message.answer("Fayllarni yuborishingiz mumkin:", reply_markup=files_receiving_kb())
    except Exception as e:
        await callback.message.edit_text(f"❌ Xatolik: {e}")
    await callback.answer()

@router.callback_query(F.data == "admin_add_prompt")
async def cb_admin_add_prompt(callback: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_for_admin_id)
    await callback.message.answer("✍️ <b>Qo'shmoqchi bo'lgan yangi adminning Telegram ID raqamini yuboring:</b>\n\n<i>Masalan: <code>1234567890</code></i>", parse_mode="HTML", reply_markup=cancel_to_main_kb())
    await callback.answer()

@router.message(BotStates.waiting_for_admin_id)
async def handle_admin_id_input(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if not text.isdigit():
        await message.answer("⚠️ Iltimos, faqat raqamlardan iborat to'g'ri Telegram ID yuboring!")
        return
    new_admin_id = int(text)
    success = add_admin(user_id=new_admin_id, username=None, full_name="Yangi Admin", added_by=message.from_user.id)
    await state.clear()
    if success:
        await message.answer(f"✅ <b>Yangi admin qo'shildi:</b> <code>{new_admin_id}</code>", parse_mode="HTML", reply_markup=main_menu_kb())
    else:
        await message.answer("❌ Adminni qo'shishda xatolik yuz berdi.", reply_markup=main_menu_kb())

@router.callback_query(F.data == "admin_remove_list")
async def cb_admin_remove_list(callback: CallbackQuery):
    admins = get_admins()
    buttons = [[InlineKeyboardButton(text=f"❌ O'chirish: {adm['user_id']}", callback_data=f"del_adm:{adm['user_id']}")] for adm in admins]
    buttons.append([InlineKeyboardButton(text="🔙 Bekor qilish", callback_data="cancel_action")])
    await callback.message.edit_text("➖ <b>O'chirmoqchi bo'lgan adminni tanlang:</b>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()

@router.callback_query(F.data.startswith("del_adm:"))
async def cb_delete_admin(callback: CallbackQuery):
    target_id = int(callback.data.split(":")[1])
    admins = get_admins()
    if len(admins) <= 1:
        await callback.answer("⚠️ Botda kamida 1 ta admin qolishi shart!", show_alert=True)
        return
    remove_admin(target_id)
    await callback.message.edit_text(f"🗑️ <b>Admin o'chirildi:</b> <code>{target_id}</code>", parse_mode="HTML")
    await callback.answer("O'chirildi")

@router.callback_query(F.data == "cancel_action")
async def cb_cancel_action(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.message.answer("🔙 Asosiy menyu", reply_markup=main_menu_kb())
    await callback.answer()


# =====================================================================
# KERAKSIZ SAHIFANI O'CHIRISH (MANGA CLEANER HANDLERS)
# =====================================================================
def _clear_user_remove_targets(user_id: int, keep_path: Optional[Path] = None) -> None:
    try:
        for p in REMOVE_TARGETS_DIR.glob(f"target_{user_id}_*.png"):
            if keep_path is not None and p == keep_path:
                continue
            try:
                p.unlink()
            except Exception:
                pass
    except Exception:
        pass


def _cleanup_stale_remove_targets(max_age_seconds: int = 86400) -> None:
    now = time.time()
    try:
        for p in REMOVE_TARGETS_DIR.glob("target_*.png"):
            try:
                if now - p.stat().st_mtime > max_age_seconds:
                    p.unlink()
            except Exception:
                pass
    except Exception:
        pass


@router.message(BotStates.waiting_for_cleaner_target)
async def handle_cleaner_target_received(message: Message, state: FSMContext, bot: Bot):
    if not is_image_message(message):
        await message.answer("⚠️ Iltimos, o'chirilishi kerak bo'lgan sahifaning rasmini yoki skrinshotini (PNG / JPG) yuboring!")
        return

    user_id = message.from_user.id
    timestamp = int(time.time() * 1000)
    raw_path = REMOVE_TARGETS_DIR / f"raw_{user_id}_{timestamp}.bin"
    target_path = REMOVE_TARGETS_DIR / f"target_{user_id}_{timestamp}.png"
    try:
        file_id = message.photo[-1].file_id if message.photo else message.document.file_id
        tg_file = await get_file_with_retry(bot, file_id, attempts=3)
        await download_file_resilient(bot, tg_file.file_path, str(raw_path))

        def _normalize_target():
            with Image.open(raw_path) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.save(target_path, "PNG")

        await asyncio.to_thread(_normalize_target)
        _clear_user_remove_targets(user_id, keep_path=target_path)
    except Exception as e:
        await message.answer(f"❌ Namuna rasmni yuklab olishda xatolik: {html.escape(str(e))}", parse_mode="HTML")
        return
    finally:
        if raw_path.exists():
            try:
                raw_path.unlink()
            except Exception:
                pass

    await state.update_data(cleaner_target=str(target_path))
    await state.set_state(BotStates.waiting_for_cleaner_files)

    text = (
        "✅ <b>Namuna sahifa rasmi qabul qilindi!</b>\n\n"
        "📤 <b>Endi tozalanishi kerak bo'lgan manga fayllarini (PDF, ZIP, CBZ yoki rasm) yuboring:</b>\n"
        "<i>(Istalgancha fayl yuborishingiz mumkin — har biridan mos sahifalar o'chirilib, navbat bilan qaytariladi.)</i>\n\n"
        "Tugatish uchun pastdagi <b>«🔙 Bekor qilish»</b> tugmasini bosing."
    )
    await message.answer(text, parse_mode="HTML", reply_markup=files_receiving_kb())


@router.message(BotStates.waiting_for_cleaner_files, F.document | F.photo)
async def handle_cleaner_files_in_queue(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    target_img = data.get("cleaner_target")
    if not target_img or not os.path.exists(target_img):
        await state.set_state(BotStates.waiting_for_cleaner_target)
        await message.answer(
            "⚠️ Namuna sahifa rasmi topilmadi. Iltimos, o'chiriladigan sahifa rasmini qaytadan yuboring.",
            reply_markup=cancel_to_main_kb(),
        )
        return

    chat_id = message.chat.id
    now = time.time()
    batch_key = (chat_id, "cleaner")

    if batch_key not in USER_BATCHES:
        USER_BATCHES[batch_key] = {
            "messages": [],
            "active_logo": target_img,
            "task_mode": "cleaner",
            "status_msg": None,
            "last_received": now,
            "timer_task": None,
        }

    batch = USER_BATCHES[batch_key]
    if not any(m.message_id == message.message_id for m in batch["messages"]):
        batch["messages"].append(message)
    batch["last_received"] = now
    batch["active_logo"] = target_img
    batch["task_mode"] = "cleaner"

    if batch.get("timer_task") is None or batch["timer_task"].done():
        batch["timer_task"] = asyncio.create_task(handle_user_batch_timer(batch_key, bot))


# =====================================================================
# QAT'IY KETMA-KET NAVBATGA QO'SHISH (1-BY-1)
# =====================================================================
@router.message(BotStates.waiting_for_files, F.document | F.photo)
async def handle_incoming_files_in_queue(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    active_logo = data.get("active_logo")

    if not active_logo or not os.path.exists(active_logo):
        saved_logo = get_user_saved_logo(message.from_user.id)
        if saved_logo and os.path.exists(saved_logo):
            active_logo = saved_logo
            await state.update_data(active_logo=active_logo)
        else:
            await message.answer("⚠️ Logotip topilmadi! Iltimos, '📁 File logo qo'yish' tugmasini bosing.")
            return

    chat_id = message.chat.id
    now = time.time()
    batch_key = (chat_id, "logo")

    # Race conditiondan himoyalangan sinxron navbatga yig'ish
    if batch_key not in USER_BATCHES:
        USER_BATCHES[batch_key] = {
            "messages": [],
            "active_logo": active_logo,
            "task_mode": "logo",
            "status_msg": None,
            "last_received": now,
            "timer_task": None
        }

    batch = USER_BATCHES[batch_key]
    if not any(m.message_id == message.message_id for m in batch["messages"]):
        batch["messages"].append(message)
    batch["last_received"] = now
    batch["active_logo"] = active_logo
    batch["task_mode"] = "logo"

    if batch.get("timer_task") is None or batch["timer_task"].done():
        batch["timer_task"] = asyncio.create_task(handle_user_batch_timer(batch_key, bot))


@router.message(F.document)
async def handle_direct_document_upload(message: Message, state: FSMContext, bot: Bot):
    current_state = await state.get_state()
    if current_state in (
        BotStates.waiting_for_new_logo,
        BotStates.waiting_for_permanent_logo,
        BotStates.waiting_for_admin_id,
        BotStates.waiting_for_cleaner_target,
        BotStates.waiting_for_cleaner_files,
    ):
        return

    user_id = message.from_user.id
    saved_logo = get_user_saved_logo(user_id)
    if saved_logo and os.path.exists(saved_logo):
        await state.update_data(active_logo=saved_logo)
        await state.set_state(BotStates.waiting_for_files)
        await handle_incoming_files_in_queue(message, state, bot)
    else:
        await message.answer(
            "⚠️ <b>Logotip tanlanmagan!</b>\n\n"
            "Fayllarga logotip qo'yish uchun quyidagi menyudan <b>«📁 File logo qo'yish»</b> tugmasini bosing yoki avval doimiy logotip yuklang.",
            parse_mode="HTML",
            reply_markup=main_menu_kb()
        )


@router.message()
async def handle_direct_photo_upload(message: Message, state: FSMContext, bot: Bot):
    current_state = await state.get_state()
    if current_state in (
        BotStates.waiting_for_files,
        BotStates.waiting_for_new_logo,
        BotStates.waiting_for_permanent_logo,
        BotStates.waiting_for_admin_id,
        BotStates.waiting_for_cleaner_target,
        BotStates.waiting_for_cleaner_files,
    ):
        return
    if is_image_message(message):
        file_id = message.photo[-1].file_id if message.photo else message.document.file_id
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⭐ Doimiy logo sifatida saqlash", callback_data=f"save_as_perm:{file_id}")],
            [InlineKeyboardButton(text="📁 Joriy fayllarga logo qilish", callback_data=f"save_as_curr:{file_id}")],
            [InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_action")]
        ])
        await message.reply(
            "🖼️ <b>Rasm qabul qilindi!</b>\n\nUshbu rasmni nima qilmoqchisiz?",
            parse_mode="HTML",
            reply_markup=kb
        )


# =====================================================================
# RENDER HEALTH CHECK SERVER VA SELF-PING
# =====================================================================
async def run_health_server():
    global health_server_started
    if health_server_started:
        return
    try:
        app = web.Application()
        async def health(request):
            return web.Response(text="Bot is running!")
        app.router.add_get("/", health)
        app.router.add_get("/health", health)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
        health_server_started = True
        print(f"Health check server listening on port {PORT}", flush=True)
    except Exception as e:
        print(f"Health server error: {e}", flush=True)


async def auto_self_ping():
    base_url = (
        os.getenv("RENDER_EXTERNAL_URL")
        or os.getenv("APP_URL")
        or os.getenv("SELF_PING_URL")
    )
    if not base_url and os.getenv("RENDER_EXTERNAL_HOSTNAME"):
        base_url = f"https://{os.getenv('RENDER_EXTERNAL_HOSTNAME')}"
    if not base_url:
        return
    ping_url = f"{base_url.rstrip('/')}/health"
    while True:
        await asyncio.sleep(300)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
                async with s.get(ping_url) as resp:
                    await resp.read()
        except Exception:
            pass


# =====================================================================
# POLLING STARTUP VA SHUTDOWN
# =====================================================================
async def on_startup(bot: Bot, dp: Dispatcher):
    global task_queue, worker_task
    if task_queue is None:
        task_queue = asyncio.Queue()
    init_db()
    _cleanup_stale_remove_targets()

    if not health_server_started:
        await run_health_server()

    asyncio.create_task(auto_self_ping())

    if worker_task is not None:
        worker_task.cancel()
    worker_task = asyncio.create_task(queue_worker_loop(bot))

    await bot.delete_webhook(drop_pending_updates=True)


async def on_shutdown(bot: Bot):
    await bot.session.close()


# =====================================================================
# ASOSIY ISHGA TUSHIRISH (MAIN)
# =====================================================================
def main():
    if not BOT_TOKEN:
        print("BOT_TOKEN topilmadi!")
        return

    api_url = LOCAL_API_URL
    if os.getenv("RENDER"):
        if "localhost" in api_url or "127.0.0.1" in api_url:
            api_url = api_url.replace("localhost", "157.173.110.5").replace("127.0.0.1", "157.173.110.5")
        if not api_url:
            api_url = "http://157.173.110.5:8081"

    async def run_polling():
        global USING_LOCAL_API, ACTIVE_API_LIMIT_MB
        nonlocal api_url

        # Render port check har doim birinchi soniyadanoq muvaffaqiyatli bo'lishi uchun:
        await run_health_server()

        _bot = None
        use_local = False
        is_local = os.getenv("IS_LOCAL", "").lower() in ("true", "1", "yes")
        if api_url:
            for attempt in range(1, 6):
                test_session = CompatAiohttpSession(
                    api=TelegramAPIServer.from_base(api_url, is_local=is_local),
                    timeout=15
                )
                try:
                    test_bot = Bot(token=BOT_TOKEN, session=test_session)
                    await asyncio.wait_for(test_bot.get_me(), timeout=12.0)
                    use_local = True
                    print(f"Local Bot API muvaffaqiyatli ulandi: {api_url} (attempt {attempt})", flush=True)
                    break
                except Exception as e:
                    print(f"Local Bot API ulanish urinishi {attempt}/5 muvaffaqiyatsiz ({e})", flush=True)
                    if attempt < 5:
                        await asyncio.sleep(2 * attempt)
                finally:
                    try:
                        await test_session.close()
                    except Exception:
                        pass

        USING_LOCAL_API = use_local
        ACTIVE_API_LIMIT_MB = 2000 if use_local else 50

        if use_local:
            _session = CompatAiohttpSession(
                api=TelegramAPIServer.from_base(api_url, is_local=is_local),
                timeout=3600
            )
            _bot = Bot(token=BOT_TOKEN, session=_session)
        else:
            _session = CompatAiohttpSession(timeout=3600)
            _bot = Bot(token=BOT_TOKEN, session=_session)
            print("Standart Telegram API ishlatilmoqda (Max 20/50 MB).", flush=True)

        _dp = Dispatcher(storage=MemoryStorage())
        _dp.include_router(router)

        try:
            await on_startup(_bot, _dp)
            await _dp.start_polling(_bot)
        finally:
            if _bot:
                await on_shutdown(_bot)

    asyncio.run(run_polling())


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, SystemExit):
        pass
