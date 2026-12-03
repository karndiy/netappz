import hashlib
import hmac
import io
import json
import math
import mimetypes
import os
import re
import secrets
import sqlite3
import shutil
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import click
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_session import Session
from markupsafe import Markup, escape
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import chat
import checkers
import converters
import google_docs
import pdf_editor
import pdf_word
import youtube


# Settings that can be changed on the Settings page. A saved value overrides the
# server's environment (.env); clearing it falls back to the environment again.
SETTING_GROUPS = [
    {
        "section": "ai",
        "title": "Chat AI",
        "description": "Used by the Chat page and the Telegram bot.",
        "fields": [
            {
                "name": "CHAT_PROVIDER", "label": "AI provider", "default": chat.DEFAULT_PROVIDER,
                "options": [
                    ("anthropic", "Claude (Anthropic API)"),
                    ("local", "Local AI (OpenAI-compatible server)"),
                ],
                "help": "Claude uses the Anthropic settings below; Local AI uses the Local AI settings.",
            },
            {
                "name": "ANTHROPIC_API_KEY", "label": "Anthropic API key", "secret": True,
                "help": "Create one at platform.claude.com/settings/keys. Usage is billed to this key.",
            },
            {
                "name": "CHAT_MODEL", "label": "Model", "default": chat.DEFAULT_MODEL,
                "choices": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-1"],
                "help": "Pick a model or type another model ID.",
            },
            {
                "name": "CHAT_EFFORT", "label": "Effort", "default": chat.DEFAULT_EFFORT,
                "options": [("low", "Low: fastest"), ("medium", "Medium: balanced"), ("high", "High: thorough"),
                            ("xhigh", "Extra high: for hard problems"), ("max", "Max: most thorough, slowest")],
                "help": "How hard Claude thinks before replying. Higher levels cost more. Claude only.",
            },
            {
                "name": "CHAT_INSTRUCTIONS", "label": "Extra instructions", "multiline": True,
                "help": "Optional. For example: Always reply in Thai.",
            },
        ],
    },
    {
        "section": "ai",
        "title": "Local AI",
        "description": "An OpenAI-compatible server on your network or company, such as Open WebUI, vLLM, LM Studio, or Ollama.",
        "fields": [
            {
                "name": "LOCAL_AI_URL", "label": "API base URL", "default": chat.DEFAULT_LOCAL_URL,
                "help": "The address that ends before /chat/completions. Open WebUI: https://<server>/api/v1",
            },
            {
                "name": "LOCAL_AI_API_KEY", "label": "API key", "secret": True,
                "help": "Open WebUI: Settings → Account → API keys. Leave empty if the server needs no key.",
            },
            {
                "name": "LOCAL_AI_MODELS", "label": "Models", "multiline": True, "rows": 3,
                "default": "\n".join(chat.DEFAULT_LOCAL_MODELS),
                "help": "One model ID per line, as the server lists it. Add a line to make another model available.",
            },
            {
                "name": "LOCAL_AI_MODEL", "label": "Model to use", "default": chat.DEFAULT_LOCAL_MODEL,
                "options": [],  # Filled from the Models list.
                "help": "Chat and the Telegram bot reply with this model. Save after adding a model to pick it here.",
            },
        ],
    },
    {
        "key": "telegram",
        "section": "telegram",
        "title": "Telegram bot",
        "description": "Chat with the AI from your phone. Changes apply within about a minute.",
        "fields": [
            {
                "name": "TELEGRAM_BOT_TOKEN", "label": "Bot token", "secret": True,
                "help": "From @BotFather in Telegram. Leave empty to turn the bot off.",
            },
            {
                "name": "TELEGRAM_ALLOWED_USERS", "label": "Allowed user IDs",
                "help": "Comma-separated Telegram user IDs. Message the bot once and it replies with your ID.",
            },
        ],
    },
    {
        "section": "google",
        "title": "Google Docs",
        "description": "Lets IT support make a Google Doc of a job sheet and share its link, and list every job "
                       "in a Google Sheet. The files "
                       "are made in the Google account that the refresh token belongs to.",
        "fields": [
            {
                "name": "GOOGLE_CLIENT_ID", "label": "OAuth client ID",
                "help": "Google Cloud console → APIs & Services → Credentials: an OAuth client ID, with the Google Drive API turned on.",
            },
            {
                "name": "GOOGLE_CLIENT_SECRET", "label": "OAuth client secret", "secret": True,
                "help": "Shown with the client ID.",
            },
            {
                "name": "GOOGLE_REFRESH_TOKEN", "label": "Refresh token", "secret": True,
                "help": "Get one with Refresh token below (or from the OAuth 2.0 Playground with your own client ID "
                        "and the scope https://www.googleapis.com/auth/drive.file).",
            },
            {
                "name": "GOOGLE_DRIVE_FOLDER", "label": "Drive folder ID",
                "help": "Optional. The ID at the end of a Drive folder's address; new documents go there. "
                        "Empty puts them in My Drive.",
            },
        ],
    },
]
SETTING_FIELDS = {field["name"]: field for group in SETTING_GROUPS for field in group["fields"]}
# The Settings page's categories: personal ones for everyone, the rest for administrators.
SETTINGS_SECTIONS = [
    {"key": "account", "title": "Profile & password", "icon": "👤", "admin": False,
     "description": "Your profile photo, a few words about you, and your password."},
    {"key": "notifications", "title": "Notifications", "icon": "🔔", "admin": False,
     "description": "Choose what you're told about, whether alerts pop up, and whether the top bar shows your points."},
    {"key": "appearance", "title": "Appearance", "icon": "🎨", "admin": False,
     "description": "A light or dark look and the language for every page."},
    {"key": "users", "title": "Users & sign-up", "icon": "👥", "admin": True,
     "description": "Add people, approve new accounts, and choose who can sign up."},
    {"key": "ai", "title": "Chat AI", "icon": "🤖", "admin": True,
     "description": "The AI that answers on the Chat page and in Telegram."},
    {"key": "telegram", "title": "Telegram bot", "icon": "✈️", "admin": True,
     "description": "Chat with the AI from your phone through a Telegram bot."},
    {"key": "google", "title": "Google Docs", "icon": "📄", "admin": True,
     "description": "Connect a Google account so IT support job sheets can be shared as Google Docs, and jobs listed in a Google Sheet."},
    {"key": "announcements", "title": "Announcements", "icon": "📣", "admin": True,
     "description": "Messages that float at the top of every page, colored by how important they are."},
    {"key": "server", "title": "Server", "icon": "🖥️", "admin": True,
     "description": "Storage, database and version. Changed in the server's files."},
    {"key": "activity", "title": "Activity log", "icon": "📜", "admin": True,
     "description": "What people do in the app: notes, chat messages, Feed posts and comments, conversions and uploads."},
    {"key": "system", "title": "System & backups", "icon": "🩺", "admin": True,
     "description": "Automatic checks of the database, Redis, disk and backups, and the database backups."},
    {"key": "dashboard", "title": "System dashboard", "icon": "📊", "admin": True,
     "description": "Docker, disks (HDD), speed, and power and load of the server at a glance."},
]
SECTION_KEYS = {section["key"]: section for section in SETTINGS_SECTIONS}
# Looks people can choose under Settings → Appearance; "auto" follows the device.
THEMES = {"auto": "Match my device", "light": "Light", "dark": "Dark"}
# Languages people can choose under Settings → Appearance, each named in its own language.
# Thai is the main language: it is used until someone picks another.
LANGUAGES = {"th": "ไทย", "en": "English", "lo": "ລາວ", "zh": "中文", "ru": "Русский", "es": "Español", "la": "Latina"}
DEFAULT_LANGUAGE = "th"
# Words shown around the app, by their English text. Anything missing here is shown in English,
# so pages can be translated a few at a time: add the English text and the other languages below.
TRANSLATIONS = {
    "Network Files": {"th": "Network Files", "lo": "Network Files", "zh": "Network Files", "ru": "Network Files",
                      "es": "Network Files", "la": "Network Files"},
    "Feed": {"th": "ฟีด", "lo": "ຟີດ", "zh": "动态", "ru": "Лента", "es": "Novedades", "la": "Nuntii"},
    "Files": {"th": "ไฟล์", "lo": "ໄຟລ໌", "zh": "文件", "ru": "Файлы", "es": "Archivos", "la": "Fasciculi"},
    "Notes": {"th": "โน้ต", "lo": "ບັນທຶກ", "zh": "笔记", "ru": "Заметки", "es": "Notas", "la": "Notae"},
    "Chat": {"th": "แชท", "lo": "ແຊັດ", "zh": "聊天", "ru": "Чат", "es": "Chat", "la": "Colloquium"},
    "Convert": {"th": "แปลงไฟล์", "lo": "ແປງໄຟລ໌", "zh": "转换", "ru": "Конвертер", "es": "Convertir",
                "la": "Convertere"},
    "Support": {"th": "แจ้งซ่อม IT", "lo": "ແຈ້ງສ້ອມ IT", "zh": "IT 支持", "ru": "IT-поддержка", "es": "Soporte TI",
                "la": "Auxilium IT"},
    "Mediaz": {"th": "Mediaz", "lo": "Mediaz", "zh": "Mediaz", "ru": "Mediaz", "es": "Mediaz", "la": "Mediaz"},
    "Games": {"th": "เกม", "lo": "ເກມ", "zh": "游戏", "ru": "Игры", "es": "Juegos", "la": "Ludi"},
    "Missions": {"th": "ภารกิจ", "lo": "ພາລະກິດ", "zh": "任务", "ru": "Миссии", "es": "Misiones", "la": "Munera"},
    "Update log": {"th": "บันทึกอัปเดต", "lo": "ບັນທຶກການອັບເດດ", "zh": "更新日志", "ru": "Журнал обновлений",
                   "es": "Registro de cambios", "la": "Acta renovationum"},
    "Help": {"th": "ช่วยเหลือ", "lo": "ຊ່ວຍເຫຼືອ", "zh": "帮助", "ru": "Справка", "es": "Ayuda", "la": "Auxilium"},
    "Main navigation": {"th": "เมนูหลัก", "lo": "ເມນູຫຼັກ", "zh": "主导航", "ru": "Главное меню",
                        "es": "Navegación principal", "la": "Navigatio principalis"},
    "Notifications": {"th": "การแจ้งเตือน", "lo": "ການແຈ້ງເຕືອນ", "zh": "通知", "ru": "Уведомления",
                      "es": "Notificaciones", "la": "Nuntiationes"},
    "{count} unread": {"th": "ยังไม่อ่าน {count}", "lo": "ຍັງບໍ່ໄດ້ອ່ານ {count}", "zh": "{count} 条未读",
                       "ru": "непрочитанных: {count}", "es": "{count} sin leer", "la": "{count} non lecta"},
    "Your profile": {"th": "โปรไฟล์ของคุณ", "lo": "ໂປຣໄຟລ໌ຂອງທ່ານ", "zh": "我的资料", "ru": "Ваш профиль",
                     "es": "Tu perfil", "la": "Pagina tua"},
    "Wallet": {"th": "กระเป๋าเงิน", "lo": "ກະເປົາເງິນ", "zh": "钱包", "ru": "Кошелёк", "es": "Billetera",
               "la": "Crumena"},
    "{count} points": {"th": "{count} แต้ม", "lo": "{count} ຄະແນນ", "zh": "{count} 积分", "ru": "{count} баллов",
                       "es": "{count} puntos", "la": "{count} puncta"},
    "Settings": {"th": "ตั้งค่า", "lo": "ຕັ້ງຄ່າ", "zh": "设置", "ru": "Настройки", "es": "Ajustes", "la": "Optiones"},
    "Log out": {"th": "ออกจากระบบ", "lo": "ອອກຈາກລະບົບ", "zh": "退出登录", "ru": "Выйти", "es": "Cerrar sesión",
                "la": "Exire"},
    "Language": {"th": "ภาษา", "lo": "ພາສາ", "zh": "语言", "ru": "Язык", "es": "Idioma", "la": "Lingua"},
    "Used for the menu, the top bar and this page, on every device you sign in with.": {
        "th": "ใช้กับเมนู แถบด้านบน และหน้านี้ ในทุกอุปกรณ์ที่คุณลงชื่อเข้าใช้",
        "lo": "ໃຊ້ກັບເມນູ, ແຖບດ້ານເທິງ ແລະ ໜ້ານີ້ ໃນທຸກອຸປະກອນທີ່ທ່ານເຂົ້າສູ່ລະບົບ",
        "zh": "用于菜单、顶栏和本页，适用于你登录的所有设备。",
        "ru": "Для меню, верхней панели и этой страницы на всех устройствах, где вы входите.",
        "es": "Se usa en el menú, la barra superior y esta página, en todos los dispositivos donde inicias sesión.",
        "la": "Ad indicem, ad tabulam superiorem et ad hanc paginam in omnibus machinis tuis adhibetur."},
    "Save": {"th": "บันทึก", "lo": "ບັນທຶກ", "zh": "保存", "ru": "Сохранить", "es": "Guardar", "la": "Servare"},
    "Language set to {name}.": {"th": "ตั้งภาษาเป็น{name}แล้ว", "lo": "ຕັ້ງພາສາເປັນ{name}ແລ້ວ",
                                "zh": "语言已设为{name}。", "ru": "Язык изменён: {name}.",
                                "es": "Idioma cambiado a {name}.", "la": "Lingua mutata: {name}."},
    "Choose one of the languages in the list.": {
        "th": "เลือกภาษาจากรายการ", "lo": "ເລືອກພາສາຈາກລາຍການ", "zh": "请从列表中选择一种语言。",
        "ru": "Выберите язык из списка.", "es": "Elige uno de los idiomas de la lista.",
        "la": "Linguam ex indice elige."},
    # The Help page; its topics are in HELP_TOPICS_TH.
    "Help topics": {"th": "หัวข้อช่วยเหลือ", "lo": "ຫົວຂໍ້ຊ່ວຍເຫຼືອ", "zh": "帮助主题", "ru": "Разделы справки",
                    "es": "Temas de ayuda", "la": "Capita auxilii"},
    "How to use each part of Network Files, step by step. Up to date with version {version}.": {
        "th": "วิธีใช้แต่ละส่วนของ Network Files ทีละขั้นตอน ข้อมูลเป็นปัจจุบันถึงเวอร์ชัน {version}",
        "lo": "ວິທີໃຊ້ແຕ່ລະສ່ວນຂອງ Network Files ເທື່ອລະຂັ້ນຕອນ. ອັບເດດເຖິງເວີຊັນ {version}.",
        "zh": "逐步说明 Network Files 各部分的用法，内容更新至 {version} 版。",
        "ru": "Как пользоваться каждой частью Network Files, шаг за шагом. Актуально для версии {version}.",
        "es": "Cómo usar cada parte de Network Files, paso a paso. Actualizado a la versión {version}.",
        "la": "Quomodo quaeque pars Network Files adhibeatur, gradatim. Ad versionem {version} renovatum."},
    "What's new in version {version}": {"th": "มีอะไรใหม่ในเวอร์ชัน {version}", "lo": "ມີຫຍັງໃໝ່ໃນເວີຊັນ {version}",
                                        "zh": "{version} 版新功能", "ru": "Что нового в версии {version}",
                                        "es": "Novedades de la versión {version}", "la": "Nova in versione {version}"},
    "See all patch notes": {"th": "ดูบันทึกอัปเดตทั้งหมด", "lo": "ເບິ່ງບັນທຶກການອັບເດດທັງໝົດ", "zh": "查看全部更新说明",
                            "ru": "Все заметки о выпусках", "es": "Ver todas las notas de versión",
                            "la": "Omnes notas renovationum vide"},
    "For administrators": {"th": "สำหรับผู้ดูแลระบบ", "lo": "ສຳລັບຜູ້ດູແລລະບົບ", "zh": "管理员须知",
                           "ru": "Для администраторов", "es": "Para administradores", "la": "Administratoribus"},
    "Open {name}": {"th": "เปิด{name}", "lo": "ເປີດ{name}", "zh": "打开{name}", "ru": "Открыть: {name}",
                    "es": "Abrir {name}", "la": "Aperi: {name}"},
}


def translate(text, language, **values):
    """The words for this English text in the language, or the English text when there is no translation yet."""
    words = TRANSLATIONS.get(text, {}).get(language, text)
    return words.format(**values) if values else words

# Alerts people can turn off. Sign-up and approval alerts are always sent.
NOTIFY_KINDS = {
    "mention": "Someone @mentions you in a post or comment",
    "comment": "Comments on your posts and on posts you commented on",
    "like": "Likes on your posts",
    "post": "New posts from other people",
    "request": "News about requests on the Update log",
    "mission": "New missions, and news about mission work",
    "wallet": "Points you receive in your wallet",
    "game": "Someone joins your game room, or a game you play ends",
    "support": "IT support jobs: new jobs, and news about yours",
}
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,99}")
LOCAL_URL = re.compile(r"https?://[^\s/]+(/\S*)?")
USERNAME = re.compile(r"[A-Za-z0-9._@-]{2,40}")
MIN_PASSWORD = 8
TELEGRAM_TOKEN = re.compile(r"\d+:[A-Za-z0-9_-]{30,}")
TELEGRAM_USERS = re.compile(r"-?\d+(,-?\d+)*")


# The Help page: how to use each part of the app, in plain words. Keep it in step with the app:
# with every update, change the topics that update touches (or add one for a new page), then set
# HELP_VERSION to the new version. A test fails until HELP_VERSION matches the newest entry below.
HELP_VERSION = "1.81.0"
HELP_TOPICS = [
    {
        "key": "start", "title": "Getting started", "icon": "👋", "endpoint": None,
        "summary": "Network Files is a shared space for your team: files, posts, notes, an AI chat, converters, missions and points, IT support, games and a media player.",
        "steps": [
            "Open the app at http://netappz.local from any phone, tablet or computer on the same network.",
            "Sign in with your username and password. No account yet? Choose Sign up on the sign-in page; an administrator may need to approve it before you can sign in.",
            "The menu down the left side (across the top on phones) takes you to each part of the app. Hold the pointer over an icon to see its name.",
            "After you sign in you land on the Feed, the home page. The logo at the top of the menu always brings you back to it.",
            "At the bottom of the menu are Notifications, your profile, Wallet with your points, Settings and Log out.",
            "The app is in Thai until you choose another language under Settings → Appearance → Language. The menu and Help are translated into Thai so far; other pages are still in English and are being translated a few at a time.",
            "Help (the ? icon in the menu) explains every part of the app and says which version it covers. What's new at the top lists the changes in the latest version; press a topic to jump to it.",
            "Messages floating across the top of the page are announcements from an administrator. Press ✕ to close one on this device.",
        ],
        "admin": [
            "The very first visit creates the administrator account. Administrators see extra buttons and the Administration part of Settings.",
            "To set the app up on a new computer, follow install.md in the project folder. It is written so you, Claude or another AI assistant can follow it step by step.",
        ],
    },
    {
        "key": "feed", "title": "Feed", "icon": "📰", "endpoint": "feed",
        "summary": "The home page: share posts with text, photos and videos, then like and comment on them.",
        "steps": [
            "The dashboard at the top shows your wallet balance, this month's points in and out and your reward goal, plus how many missions you can still do, today's quests and the next few missions. Tap a card to open it.",
            "Write in the new-post box under the dashboard. Add up to 10 photos (JPG, PNG, GIF, WebP, HEIC, up to 25 MB) or videos (MP4, MOV, WebM, up to 500 MB) by choosing, dragging or pasting them.",
            "Type @name to mention someone; they are notified.",
            "Press Like or double-tap a photo to like a post. Write a comment under the post, or use Reply to answer someone.",
            "Swipe or use the arrows to move between photos in a post; tap a photo to see it full size. Long posts fold with See more, and older posts load as you scroll.",
            "The ⋯ menu on your own posts lets you edit or delete them, and copy a link to any post. You can delete your own comments, and comments on your posts.",
            "Members are listed on the right on a computer, and in a row at the top on phones. Click someone's name or photo to see their profile and all their posts.",
        ],
    },
    {
        "key": "files", "title": "Files", "icon": "📁", "endpoint": "index",
        "summary": "Shared folders on the server that everyone on the network can use, laid out like Google Drive.",
        "steps": [
            "Files is the second icon in the menu, just below Feed (the address is /files).",
            "Click a folder to open it. The path under the title (Home › folder › …) takes you back up.",
            "Press ＋ New to make a folder, upload files or upload a whole folder. Uploads start as soon as you choose the files. You can also drag files from your computer onto the page to upload them into the folder you are in.",
            "While files upload or download, the Transfers panel in the bottom right shows a progress bar, how much is done and a Cancel button for each one. The page opens the folder again when uploads finish. Downloads over 1 GB use the browser's own download instead.",
            "Who can see uploads (in the ＋ New menu) picks Public (everyone) or Private (only you and administrators).",
            "The search box finds files and folders by name in the folder you are in and every folder inside it. Each result says where it is; ⋮ → Show file location opens its folder.",
            "Type narrows the list to folders, documents, spreadsheets, PDFs, images, videos and more; Owned by me shows only files you uploaded. Clear filters shows everything again.",
            "Sort by name, last modified or file size, from the sort button or by clicking a column heading. ☰ shows a list and ▦ shows a grid of cards; the app remembers your choice.",
            "Files you upload are yours: the Owner column says me, and each file shows how many times it was downloaded. 🔒 Private marks private files.",
            "Click a file to download it. The ⋮ button on each item has Details, Download (a ZIP for folders, without other people's private files), Make private or Make public, Rename and Delete.",
            "Pictures show a small preview instead of an icon, in both the list and the grid. ⋮ → Details opens a panel with a bigger preview and the file's type, size, picture size in pixels, when a photo was taken and on what camera (if the photo says so), last modified, folder, owner, who can see it and downloads. For a folder it says how many folders and files are inside. ✕ or Escape closes it.",
            "Songs and videos (like MP3 and MP4) play right in the Details panel. Public ones also get a play link: ⋮ → Copy play link, or Copy in Details. Anyone on the network can open the link (like /down/play/sound.mp3) in a browser or a player such as VLC, even on a PC that isn't signed in. Private files have no link.",
            "Only the person who uploaded a file (or an administrator) can rename or delete it. Delete asks you to confirm first, and can't be undone.",
            "On a phone the list shows just the names, with the date and size underneath, and the grid shows two cards across.",
        ],
    },
    {
        "key": "notes", "title": "Notes", "icon": "📝", "endpoint": "notes",
        "summary": "Private notes that only you can see, in the style of macOS Notes.",
        "steps": [
            "Press the compose button to start a note. Notes save by themselves as you type; ⌘-S or Ctrl-S saves at once.",
            "Search finds notes by their words. The sidebar button hides the note list; full screen gives you more room.",
            "Press the pin button to keep a note at the top of the list under Pinned; press it again to unpin.",
            "Press Find in note (⌘F or Ctrl-F) and type to highlight words inside the open note. Enter or the arrows jump between matches.",
            "Web addresses become links. Select text and press Insert link (⌘K) to turn it into a named link; put the cursor on a link and press Open to visit it, or ⌘-click / Ctrl-click it.",
            "Delete a note with the bin button at the top.",
        ],
        "admin": [
            "Administrators don't see your notes, but the Activity log in Settings shows when a note was added, changed or deleted, and its title.",
        ],
    },
    {
        "key": "chat", "title": "Chat", "icon": "💬", "endpoint": "chat_page",
        "summary": "Talk with an AI assistant. Your chats are private to you.",
        "steps": [
            "Type a message and send it; the reply appears as it is written.",
            "Start a new chat for a new subject, and pick an earlier one from the list to carry on. Delete a chat you no longer need.",
            "When a reply contains code, Download code gives you every code block as files in a ZIP.",
            "If the Telegram bot is set up, you can chat from your phone too; /new starts a fresh conversation there.",
        ],
        "admin": [
            "Choose which AI answers (Claude or Local AI) and its model under Settings → Chat AI, and set up the bot under Settings → Telegram bot.",
            "Settings → Chat AI has Test now, which sends a short message and shows the answer and how long it took, and an Error log of replies that failed, with the technical cause.",
            "If the local AI refuses the API key, the message says whether no key is saved, the key is wrong or expired (make a new one on the AI server, e.g. Open WebUI: Settings → Account → API keys), or the key isn't allowed to use that model, and shows the server's own reason. Save the new key, then press Test now.",
        ],
    },
    {
        "key": "convert", "title": "Convert", "icon": "🔄", "endpoint": "convert_page",
        "summary": "Change files from one type to another, merge PDFs, edit PDFs and turn text into speech.",
        "steps": [
            "Word to PDF and PDF to Word: choose or drop a file and press Convert; the result downloads. PDF to Word reads Thai and English, including scanned pages; choose whether scanned pages are read automatically, always or never.",
            "Image to PDF puts several pictures into one PDF. PDF to Image saves each page as PNG or JPG (a ZIP when there is more than one page).",
            "Merge PDFs joins up to 50 PDFs. Drag them, or use the arrows, to set the order.",
            "Text to speech (MP3) reads Thai or English text aloud: type or paste up to 5,000 characters, or choose a .txt file, pick the language and speed, and press Make MP3. Listen on the page or download the MP3. It uses Google's voices, so the server needs internet.",
            "Edit PDF opens a PDF in the editor: change text, add text, pictures, a signature, shapes and comments, cover or redact content, add a watermark or page numbers, and rotate, reorder or delete pages. Undo and redo are there too, and your edits are kept for 12 hours if the page reloads. Download the result or save it into Files.",
            "The Conversion log lists what you converted and whether it worked. Delete single entries or clear it.",
        ],
        "admin": [
            "Administrators see everyone's conversions in the log and can delete any of them.",
        ],
    },
    {
        "key": "missions", "title": "Missions & daily quests", "icon": "🚩", "endpoint": "missions",
        "summary": "Tasks that earn points. Do the work, send it in, and get paid when it's approved.",
        "steps": [
            "Open missions are cards showing the reward, the dates and the days left. Write what you did on its card and press Submit for approval.",
            "A mission with a start date shows as Upcoming until then. After its end date it moves to Closed missions as Ended.",
            "You are notified when your work is approved (the points go to your Wallet) or sent back with a note. After a send-back you can submit again. You can withdraw work until it's approved.",
            "Daily quests, such as posting or commenting on the Feed, converting a file, uploading files, writing a note, sending a Chat message or finishing a game of Thai checkers, fill in by themselves as you use the app. When one is done, press Claim. Quests start again every day at midnight (Thailand time).",
            "Have an idea for a mission? Press ＋ Propose a mission; it starts once an administrator approves it. Add dates if you like, and a picture to promote it: it shows at the top of the mission's card. You can remove your proposal until it's approved.",
            "Reward goals are cards showing what your points can buy, such as a travel ticket, with a picture when there is one. Press Make it my goal on one to follow how close you are; it shows at the top of the page. When you have enough points, press Exchange.",
        ],
        "admin": [
            "Add missions with an optional reward, dates and picture, approve or send back work and quest claims under Needs your attention, and approve or decline proposed missions.",
            "Change a mission's dates with Change dates, and close, reopen or delete a mission from its card.",
            "Change or remove a mission's picture with Change picture on its card.",
            "Add rewards people can save for under Reward goals with ＋ New reward: a name, details, a picture, the price in points and how many there are. Turn one off from its card; turn it back on or delete it under Wallet → Exchange.",
            "Change or remove a reward's picture with Change picture on its card.",
            "Add daily quests with what to do, how many times a day and the reward, and turn them off or delete them.",
        ],
    },
    {
        "key": "support", "title": "IT support", "icon": "🛠️", "endpoint": "support",
        "summary": "Report a computer, network, printer or account problem, and follow it until it's fixed.",
        "steps": [
            "Press ＋ Ask for help and fill in the three steps: 1 the problem and its kind, 2 how urgent it is (each choice says what it means, from Low: it can wait, to Urgent: my work has stopped), 3 where it is, any details and a picture if it helps, like a screenshot of the error. Press Send to IT support.",
            "Every job gets a ticket number like IT-00042. Each job shows its number, status and urgency, a progress line (Received, In progress, Done) and a table of the kind of problem, where, who asked, when, and who is fixing it.",
            "The tabs pick which jobs to see: To do (waiting and in progress), My requests, My jobs (the ones you're fixing), Done and All. High and Urgent jobs have an orange or red edge and come first. Use the search box and the kind and urgency lists to find a job, by ticket number, problem, place or name.",
            "Can you fix it? Press Get job on a waiting job: it's yours and the person who asked is told. Press Mark as done when it's fixed, with a short note on what you did, or Hand back to let someone else take it.",
            "You're notified when someone takes your job and when it's done. If it still doesn't work, press Still not working to reopen it. You can remove your own job until someone takes it.",
            "Press ✏️ Edit on your job to change what's wrong, where, how urgent it is, the details or the picture, any time until it's done. Whoever is working on it is told.",
            "Once someone has got the job, press 📄 PDF to download a job sheet to print or keep: a table of labels and answers (Thai text included), then the details and picture.",
            "When Google Docs is connected, press 📝 Google Doc to make the job sheet as a Google Doc. The job then shows Open Google Doc and its link: press Copy link to paste it into a chat or email. Anyone with the link can view it. The Google Doc is a short report in small print: the job details, what was done, the picture and lines for both people to sign. After changes, press Update Google Doc: the same Doc is brought up to date and its link stays the same.",
            "When Google Docs is connected, press Make Google Sheet above the tabs for one Google Sheet listing every job, to do first: its ticket, problem, status, urgency, who asked and when, who is fixing it, the last change and its Google Doc link. Press Copy link to share it. It keeps the same link and updates by itself whenever a job changes; press Update Google Sheet to refresh it now.",
            "In the Google Sheet the header row is bold and stays at the top, and each job's Status is colored: yellow for Waiting, blue for In progress and green for Done. How urgent is red for Urgent, orange for High and gray for Low. The colors need the Google Sheets API turned on in the same Google Cloud project as the Drive API.",
        ],
        "admin": [
            "Administrators are told about every new job, can edit any job (even a finished one), can mark any job as done or hand it back, and can remove any job.",
            "To turn on Google Docs, open Settings → Google Docs and fill in an OAuth client ID and secret from the Google Cloud console (with the Google Drive API on, and the Google Sheets API for colors in the Google Sheet) and a refresh token for the drive.file scope, for example from the OAuth 2.0 Playground. A Drive folder ID is optional.",
            "To get a new refresh token, open Settings → Google Docs → Refresh token: press Sign in with Google, press Allow, then paste the authorization code (or the whole address) from the OAuth 2.0 Playground and press Get refresh token. The page shows when Google stops accepting it (7 days while the OAuth app is in Testing); Test the connection checks it.",
        ],
    },
    {
        "key": "games", "title": "Games: Thai checkers (หมากฮอส)", "icon": "♟️", "endpoint": "games_page",
        "summary": "Play หมากฮอส against the computer or another person, bet points on a game, or watch one.",
        "steps": [
            "Open Games in the menu. Under Play the computer, press Easy, Medium or Hard. You play White and move first.",
            "To play someone here, choose how long the room stays open and the time for each move, enter a bet in points if you like and press Create room. The game starts when someone presses Join on your room; you're notified.",
            "If nobody joins before the room's time is up, it closes by itself and you're told. In a game, the player to move sees a countdown (⏱); running out of time loses the game, and the bet.",
            "With a bet, both players put in the same points when the game starts. The winner gets them all; a draw gives them back. Resigning loses the bet.",
            "On the board, pieces that can move have a green ring. Press one, then the blue dot where it should go. For a double capture, press each landing square in turn.",
            "Capturing is compulsory and continues while you can. A man that reaches the far row becomes a king (ฮอส) that moves any distance and captures by landing right behind the piece.",
            "Under Watch a game, open any game being played to follow it live.",
        ],
        "admin": ["Administrators can cancel any room that is waiting for a player."],
    },
    {
        "key": "mediaz", "title": "Mediaz: music and video player", "icon": "🎧", "endpoint": "mediaz_page",
        "summary": "A Winamp-style player for the songs and videos in Files, on your own device or on YouTube.",
        "steps": [
            "Open Mediaz in the menu. The playlist lists every song and video in Files that you can see, folder by folder. Press one to play it.",
            "Use the buttons for previous, play, pause, stop and next, or the keys Z, X, C, V and B as in Winamp. The space bar pauses. Drag the bar under the display to jump anywhere.",
            "Shuffle (S) plays the list in a random order and Repeat (R) starts again at the end. The volume, Shuffle and Repeat are remembered on this device.",
            "Videos show in the display; songs show moving spectrum bars. ⛶ shows a video full screen.",
            "Open from this device adds songs and videos from your computer or phone to the playlist. They play in your browser and are not uploaded.",
            "YouTube: type words in Search YouTube, or paste a YouTube link, and press Search. Press a video to play it now, or ＋ to add it to the end of the playlist. The same buttons, keys and position bar control it.",
            "YouTube videos play in YouTube's own player in the display, so they need an internet connection. Some videos can't be played outside YouTube; Mediaz says so and moves on.",
            "Mediaz plays whatever your browser can: MP3, M4A/AAC, WAV, FLAC, OGG/Opus, MP4 and WebM almost everywhere. Formats such as WMA, AVI or MKV only play on some devices; if one can't play, Mediaz says so and moves on.",
        ],
    },
    {
        "key": "wallet", "title": "Wallet", "icon": "🪙", "endpoint": "wallet",
        "summary": "Your points account: balance, deposits, transfers, exchanges and the coin economy.",
        "steps": [
            "Wallet at the bottom of the menu shows your points. The account card at the top shows your balance and what came in and went out this month.",
            "Use the Deposit, Transfer, Exchange and History buttons under the card to jump to each part.",
            "Deposit: points come in when mission work or a quest is approved, or when an administrator deposits them.",
            "Transfer: choose the person, enter the amount and press Send. They are notified.",
            "Exchange: press Exchange on a reward to trade your points for it. An administrator hands it over.",
            "Coin supply and demand shows how many points exist, how many were created and used up in the last 30 days, and a chart of the last 14 days.",
            "To hide your points from the menu, turn off \"Show my points next to Wallet\" under Settings → Notifications.",
        ],
        "admin": [
            "Administrators deposit points into anyone's wallet, or take them back, and see everyone's balance and history.",
            "Under Exchange, add rewards with details, a picture, a price and how many there are, and turn them off or delete them. You are notified when someone exchanges.",
        ],
    },
    {
        "key": "notifications", "title": "Notifications", "icon": "🔔", "endpoint": "notifications",
        "summary": "News about comments, likes, mentions, missions, points, requests, games and IT support jobs.",
        "steps": [
            "The bell at the bottom of the menu shows how many are unread. New ones also pop up while the app is open.",
            "Click a notification to go to what it is about; that marks it as read.",
            "Mark one as read or unread, mark all as read, or remove the ones you have read.",
            "Choose which kinds you get, and turn pop-ups off, under Settings → Notifications.",
        ],
    },
    {
        "key": "updates", "title": "Update log & requests", "icon": "🕘", "endpoint": "updates",
        "summary": "Ask for a change, report a problem, and read what's new in each version.",
        "steps": [
            "Open New request, choose Feature or Problem, write a short title and the details, and press Send request.",
            "Each request shows its status: Waiting, Sent to Claude, In progress or Done. You are notified when it changes. Filter the list by status.",
            "A Done request shows the version that has the change, with a link to its patch notes, and a note from Claude about what was changed.",
            "The patch notes below list every version, newest first. Search finds both requests and patch notes. The newest version's notes also show at the top of Help.",
            "Requests and patch notes come a page at a time. Use the page numbers under each list, and Show … per page to see 5, 10, 20, 50 or all. Your choice is remembered.",
        ],
        "admin": [
            "Administrators change a request's status, delete it, or press Send to Claude to have the change made automatically.",
        ],
    },
    {
        "key": "settings", "title": "Settings", "icon": "⚙️", "endpoint": "settings_page",
        "summary": "Your profile, password, notifications and the look of the app.",
        "steps": [
            "Profile & password: add a profile photo and a few words about you, and change your password. Your profile page shows these with your Feed posts.",
            "Notifications: choose what you're told about, whether alerts pop up, and whether your points show next to Wallet.",
            "Appearance: choose Light, Dark or Match my device, and the language: ไทย (Thai, the main language), English, ລາວ (Lao), 中文 (Chinese), Русский (Russian), Español (Spanish) or Latina (Latin). Both apply wherever you sign in.",
        ],
        "admin": [
            "Users & sign-up: add people, approve new accounts, make someone an administrator, set passwords and choose who can sign up.",
            "Chat AI and Telegram bot: the AI behind Chat, a connection test and an error log of failed replies, and the bot for chatting from Telegram.",
            "Google Docs: connect a Google account so IT support can share job sheets as Google Docs with a link to copy.",
            "Announcements: messages that float at the top of every page, colored by how important they are.",
            "Activity log: what people do in the app, filtered by person or kind. System & backups: checks every 15 minutes (you are notified when something needs attention), database backups to download or make now, and how often backups are made and kept.",
            "Server: where files are stored, the database and the version. These are changed in the server's files.",
            "System dashboard: Docker (the container's memory and CPUs, and whether the database, Redis, backups and Telegram bot are working), each disk's free space, the server's CPU load, memory, temperature and power supply. Press Test speed to time the disk, database and Redis, and Test network to measure downloads from the server to your device.",
        ],
    },
]

# The Help page in Thai, the main language, by topic key. Keep it in step with HELP_TOPICS: the same
# topics with the same number of steps and administrator notes (a test checks). Button and menu names
# that are still in English on the pages stay in English here, so people can find them.
HELP_TOPICS_TH = {
    "start": {
        "title": "เริ่มต้นใช้งาน",
        "summary": "Network Files คือพื้นที่ใช้งานร่วมกันของทีม: ไฟล์ โพสต์ โน้ต แชทกับ AI เครื่องมือแปลงไฟล์ ภารกิจและแต้ม แจ้งซ่อม IT เกม และเครื่องเล่นสื่อ",
        "steps": [
            "เปิดแอปที่ http://netappz.local จากโทรศัพท์ แท็บเล็ต หรือคอมพิวเตอร์เครื่องใดก็ได้ที่อยู่ในเครือข่ายเดียวกัน",
            "ลงชื่อเข้าใช้ด้วยชื่อผู้ใช้และรหัสผ่าน ยังไม่มีบัญชี? กด Sign up ที่หน้าลงชื่อเข้าใช้ ผู้ดูแลระบบอาจต้องอนุมัติก่อนจึงจะเข้าใช้ได้",
            "เมนูด้านซ้าย (บนโทรศัพท์จะอยู่ด้านบน) พาไปยังแต่ละส่วนของแอป วางเมาส์บนไอคอนเพื่อดูชื่อ",
            "หลังลงชื่อเข้าใช้จะมาที่ฟีด ซึ่งเป็นหน้าแรก กดโลโก้ด้านบนของเมนูเพื่อกลับมาหน้านี้ได้เสมอ",
            "ด้านล่างของเมนูมี การแจ้งเตือน โปรไฟล์ของคุณ กระเป๋าเงินพร้อมแต้มของคุณ ตั้งค่า และออกจากระบบ",
            "แอปแสดงเป็นภาษาไทยจนกว่าคุณจะเลือกภาษาอื่นที่ ตั้งค่า → Appearance → ภาษา ตอนนี้แปลเมนูและหน้าช่วยเหลือเป็นภาษาไทยแล้ว หน้าอื่นยังเป็นภาษาอังกฤษและจะทยอยแปลเพิ่ม",
            "ช่วยเหลือ (ไอคอน ? ในเมนู) อธิบายทุกส่วนของแอปและบอกว่าครอบคลุมถึงเวอร์ชันใด ส่วน What's new ด้านบนแสดงสิ่งที่เปลี่ยนในเวอร์ชันล่าสุด กดหัวข้อเพื่อไปยังหัวข้อนั้น",
            "ข้อความที่ลอยอยู่ด้านบนของหน้าคือประกาศจากผู้ดูแลระบบ กด ✕ เพื่อปิดบนอุปกรณ์นี้",
        ],
        "admin": [
            "การเข้าใช้ครั้งแรกสุดจะสร้างบัญชีผู้ดูแลระบบ ผู้ดูแลระบบจะเห็นปุ่มเพิ่มเติมและส่วน Administration ในตั้งค่า",
            "หากจะติดตั้งแอปบนคอมพิวเตอร์เครื่องใหม่ ให้ทำตาม install.md ในโฟลเดอร์โปรเจกต์ ซึ่งเขียนไว้ให้คุณ, Claude หรือผู้ช่วย AI อื่นทำตามได้ทีละขั้น",
        ],
    },
    "feed": {
        "title": "ฟีด",
        "summary": "หน้าแรก: แชร์โพสต์ที่มีข้อความ รูปภาพ และวิดีโอ แล้วกดถูกใจและแสดงความคิดเห็น",
        "steps": [
            "แดชบอร์ดด้านบนแสดงยอดแต้มในกระเป๋าเงิน แต้มเข้าและออกของเดือนนี้ เป้าหมายรางวัล จำนวนภารกิจที่ยังทำได้ เควสต์ของวันนี้ และภารกิจถัดไป แตะการ์ดเพื่อเปิด",
            "เขียนในช่องโพสต์ใหม่ใต้แดชบอร์ด เพิ่มรูปได้สูงสุด 10 รูป (JPG, PNG, GIF, WebP, HEIC ไม่เกิน 25 MB) หรือวิดีโอ (MP4, MOV, WebM ไม่เกิน 500 MB) โดยเลือก ลาก หรือวางไฟล์",
            "พิมพ์ @ชื่อ เพื่อกล่าวถึงใครสักคน แล้วคนนั้นจะได้รับการแจ้งเตือน",
            "กด Like หรือแตะรูปสองครั้งเพื่อถูกใจโพสต์ เขียนความคิดเห็นใต้โพสต์ หรือกด Reply เพื่อตอบใครสักคน",
            "ปัดหรือกดลูกศรเพื่อเลื่อนดูรูปในโพสต์ แตะรูปเพื่อดูขนาดเต็ม โพสต์ยาวจะพับไว้พร้อมปุ่ม See more และโพสต์เก่าจะโหลดเพิ่มเมื่อเลื่อนลง",
            "เมนู ⋯ บนโพสต์ของคุณใช้แก้ไขหรือลบโพสต์ และคัดลอกลิงก์ของโพสต์ใดก็ได้ คุณลบความคิดเห็นของตัวเอง และความคิดเห็นบนโพสต์ของคุณได้",
            "รายชื่อสมาชิกอยู่ด้านขวาบนคอมพิวเตอร์ และเป็นแถวด้านบนบนโทรศัพท์ กดชื่อหรือรูปของใครสักคนเพื่อดูโปรไฟล์และโพสต์ทั้งหมดของเขา",
        ],
    },
    "files": {
        "title": "ไฟล์",
        "summary": "โฟลเดอร์ที่แชร์บนเซิร์ฟเวอร์ ทุกคนในเครือข่ายใช้ได้ หน้าตาคล้าย Google Drive",
        "steps": [
            "ไฟล์คือไอคอนที่สองในเมนู อยู่ใต้ฟีด (ที่อยู่คือ /files)",
            "กดโฟลเดอร์เพื่อเปิด เส้นทางใต้หัวเรื่อง (Home › โฟลเดอร์ › …) ใช้ย้อนกลับขึ้นไป",
            "กด ＋ New เพื่อสร้างโฟลเดอร์ อัปโหลดไฟล์ หรืออัปโหลดทั้งโฟลเดอร์ การอัปโหลดเริ่มทันทีที่เลือกไฟล์ หรือลากไฟล์จากคอมพิวเตอร์มาวางบนหน้าเพื่ออัปโหลดเข้าโฟลเดอร์ที่เปิดอยู่ก็ได้",
            "ระหว่างอัปโหลดหรือดาวน์โหลด แผง Transfers มุมขวาล่างจะแสดงแถบความคืบหน้า ปริมาณที่เสร็จแล้ว และปุ่ม Cancel ของแต่ละไฟล์ เมื่ออัปโหลดเสร็จหน้าจะเปิดโฟลเดอร์ใหม่ ไฟล์ที่ใหญ่กว่า 1 GB จะดาวน์โหลดผ่านเบราว์เซอร์โดยตรง",
            "Who can see uploads (ในเมนู ＋ New) เลือกได้ระหว่าง Public (ทุกคน) หรือ Private (เฉพาะคุณและผู้ดูแลระบบ)",
            "ช่องค้นหาจะหาไฟล์และโฟลเดอร์ตามชื่อ ในโฟลเดอร์ที่เปิดอยู่และทุกโฟลเดอร์ข้างใน ผลลัพธ์แต่ละรายการบอกตำแหน่ง ส่วน ⋮ → Show file location จะเปิดโฟลเดอร์ของไฟล์นั้น",
            "Type ใช้กรองรายการเป็นโฟลเดอร์ เอกสาร สเปรดชีต PDF รูปภาพ วิดีโอ และอื่น ๆ ส่วน Owned by me แสดงเฉพาะไฟล์ที่คุณอัปโหลด กด Clear filters เพื่อแสดงทั้งหมดอีกครั้ง",
            "เรียงตามชื่อ วันที่แก้ไขล่าสุด หรือขนาดไฟล์ ได้จากปุ่มเรียงลำดับหรือกดหัวคอลัมน์ ☰ แสดงเป็นรายการ ▦ แสดงเป็นการ์ด แอปจะจำตัวเลือกของคุณไว้",
            "ไฟล์ที่คุณอัปโหลดเป็นของคุณ: คอลัมน์ Owner จะแสดงว่า me และแต่ละไฟล์บอกจำนวนครั้งที่ถูกดาวน์โหลด 🔒 Private หมายถึงไฟล์ส่วนตัว",
            "กดไฟล์เพื่อดาวน์โหลด ปุ่ม ⋮ ของแต่ละรายการมี Details, Download (โฟลเดอร์จะได้เป็น ZIP โดยไม่รวมไฟล์ส่วนตัวของคนอื่น), Make private หรือ Make public, Rename และ Delete",
            "รูปภาพจะแสดงภาพตัวอย่างเล็ก ๆ แทนไอคอน ทั้งแบบรายการและแบบการ์ด ⋮ → Details เปิดแผงที่มีภาพตัวอย่างใหญ่ขึ้น พร้อมชนิดไฟล์ ขนาด ขนาดภาพเป็นพิกเซล วันที่ถ่ายและกล้องที่ใช้ (ถ้ารูปมีข้อมูลนี้) วันที่แก้ไขล่าสุด โฟลเดอร์ เจ้าของ ใครเห็นได้ และจำนวนดาวน์โหลด สำหรับโฟลเดอร์จะบอกจำนวนโฟลเดอร์และไฟล์ข้างใน กด ✕ หรือ Escape เพื่อปิด",
            "เพลงและวิดีโอ (เช่น MP3 และ MP4) เล่นได้เลยในแผง Details ไฟล์สาธารณะยังมีลิงก์สำหรับเล่นด้วย: ⋮ → Copy play link หรือปุ่ม Copy ใน Details ใครก็ได้ในเครือข่ายเปิดลิงก์นี้ (เช่น /down/play/sound.mp3) ในเบราว์เซอร์หรือโปรแกรมอย่าง VLC ได้ แม้เครื่องนั้นไม่ได้เข้าสู่ระบบ ไฟล์ส่วนตัวจะไม่มีลิงก์",
            "เฉพาะคนที่อัปโหลดไฟล์ (หรือผู้ดูแลระบบ) เท่านั้นที่เปลี่ยนชื่อหรือลบได้ การลบจะถามยืนยันก่อน และย้อนกลับไม่ได้",
            "บนโทรศัพท์ รายการจะแสดงแค่ชื่อ โดยมีวันที่และขนาดอยู่ด้านล่าง และแบบการ์ดจะแสดงแถวละสองใบ",
        ],
    },
    "notes": {
        "title": "โน้ต",
        "summary": "โน้ตส่วนตัวที่มีแค่คุณเห็น ในสไตล์ Notes ของ macOS",
        "steps": [
            "กดปุ่มเขียนเพื่อเริ่มโน้ตใหม่ โน้ตจะบันทึกเองขณะพิมพ์ กด ⌘-S หรือ Ctrl-S เพื่อบันทึกทันที",
            "ค้นหาโน้ตจากคำในโน้ตได้ ปุ่มแถบข้างใช้ซ่อนรายการโน้ต ส่วนเต็มหน้าจอให้พื้นที่มากขึ้น",
            "กดปุ่มปักหมุดเพื่อให้โน้ตอยู่ด้านบนของรายการใต้ Pinned กดอีกครั้งเพื่อเลิกปักหมุด",
            "กด Find in note (⌘F หรือ Ctrl-F) แล้วพิมพ์เพื่อไฮไลต์คำในโน้ตที่เปิดอยู่ กด Enter หรือลูกศรเพื่อข้ามไปยังคำที่พบถัดไป",
            "ที่อยู่เว็บจะกลายเป็นลิงก์ เลือกข้อความแล้วกด Insert link (⌘K) เพื่อทำเป็นลิงก์ที่มีชื่อ วางเคอร์เซอร์บนลิงก์แล้วกด Open เพื่อเปิด หรือ ⌘-คลิก / Ctrl-คลิก ที่ลิงก์",
            "ลบโน้ตด้วยปุ่มถังขยะด้านบน",
        ],
        "admin": [
            "ผู้ดูแลระบบไม่เห็นโน้ตของคุณ แต่ Activity log ในตั้งค่าจะแสดงว่ามีการเพิ่ม แก้ไข หรือลบโน้ตเมื่อใด พร้อมชื่อโน้ต",
        ],
    },
    "chat": {
        "title": "แชท",
        "summary": "คุยกับผู้ช่วย AI แชทของคุณเป็นส่วนตัว",
        "steps": [
            "พิมพ์ข้อความแล้วส่ง คำตอบจะค่อย ๆ แสดงขึ้นขณะที่กำลังเขียน",
            "เริ่มแชทใหม่เมื่อเปลี่ยนเรื่อง และเลือกแชทเก่าจากรายการเพื่อคุยต่อ ลบแชทที่ไม่ต้องการแล้วได้",
            "เมื่อคำตอบมีโค้ด ปุ่ม Download code จะให้โค้ดทุกส่วนเป็นไฟล์ใน ZIP",
            "ถ้าตั้งค่า Telegram bot ไว้ จะแชทจากโทรศัพท์ได้ด้วย พิมพ์ /new เพื่อเริ่มบทสนทนาใหม่",
        ],
        "admin": [
            "เลือก AI ที่จะตอบ (Claude หรือ Local AI) และโมเดลได้ที่ ตั้งค่า → Chat AI และตั้งค่าบอตที่ ตั้งค่า → Telegram bot",
            "ตั้งค่า → Chat AI มีปุ่ม Test now ซึ่งส่งข้อความสั้น ๆ แล้วแสดงคำตอบและเวลาที่ใช้ และมี Error log ของคำตอบที่ล้มเหลวพร้อมสาเหตุทางเทคนิค",
            "ถ้า Local AI ปฏิเสธ API key ข้อความจะบอกว่ายังไม่ได้บันทึกคีย์ คีย์ผิดหรือหมดอายุ (สร้างคีย์ใหม่บนเซิร์ฟเวอร์ AI เช่น Open WebUI: Settings → Account → API keys) หรือคีย์ไม่มีสิทธิ์ใช้โมเดลนั้น พร้อมเหตุผลจากเซิร์ฟเวอร์ บันทึกคีย์ใหม่แล้วกด Test now",
        ],
    },
    "convert": {
        "title": "แปลงไฟล์",
        "summary": "แปลงไฟล์จากชนิดหนึ่งเป็นอีกชนิด รวม PDF แก้ไข PDF และแปลงข้อความเป็นเสียง",
        "steps": [
            "Word to PDF และ PDF to Word: เลือกหรือลากไฟล์มาวางแล้วกด Convert ผลลัพธ์จะดาวน์โหลดเอง PDF to Word อ่านได้ทั้งภาษาไทยและอังกฤษ รวมถึงหน้าที่สแกนมา เลือกได้ว่าจะอ่านหน้าสแกนแบบอัตโนมัติ ทุกครั้ง หรือไม่อ่านเลย",
            "Image to PDF รวมรูปหลายรูปเป็น PDF เดียว PDF to Image บันทึกแต่ละหน้าเป็น PNG หรือ JPG (ได้เป็น ZIP เมื่อมีมากกว่าหนึ่งหน้า)",
            "Merge PDFs รวม PDF ได้สูงสุด 50 ไฟล์ ลากหรือกดลูกศรเพื่อจัดลำดับ",
            "Text to speech (MP3) อ่านข้อความภาษาไทยหรืออังกฤษออกเสียง: พิมพ์หรือวางข้อความได้สูงสุด 5,000 ตัวอักษร หรือเลือกไฟล์ .txt เลือกภาษาและความเร็ว แล้วกด Make MP3 ฟังบนหน้าเว็บหรือดาวน์โหลด MP3 ได้ ใช้เสียงของ Google จึงต้องให้เซิร์ฟเวอร์ต่ออินเทอร์เน็ต",
            "Edit PDF เปิด PDF ในตัวแก้ไข: แก้ข้อความ เพิ่มข้อความ รูปภาพ ลายเซ็น รูปทรง และความคิดเห็น ปิดหรือลบเนื้อหาถาวร (redact) ใส่ลายน้ำหรือเลขหน้า และหมุน จัดลำดับ หรือลบหน้า มีปุ่มเลิกทำและทำซ้ำ และงานแก้ไขจะเก็บไว้ 12 ชั่วโมงแม้หน้าโหลดใหม่ ดาวน์โหลดผลลัพธ์หรือบันทึกเข้าไฟล์ได้",
            "Conversion log แสดงรายการที่คุณแปลงและผลว่าสำเร็จหรือไม่ ลบทีละรายการหรือล้างทั้งหมดได้",
        ],
        "admin": [
            "ผู้ดูแลระบบเห็นการแปลงไฟล์ของทุกคนในบันทึก และลบรายการใดก็ได้",
        ],
    },
    "missions": {
        "title": "ภารกิจและเควสต์รายวัน",
        "summary": "งานที่ได้แต้ม ทำงาน ส่งผลงาน แล้วรับแต้มเมื่อได้รับอนุมัติ",
        "steps": [
            "ภารกิจที่เปิดอยู่เป็นการ์ดที่แสดงรางวัล วันที่ และจำนวนวันที่เหลือ เขียนสิ่งที่คุณทำบนการ์ดแล้วกด Submit for approval",
            "ภารกิจที่มีวันเริ่มจะแสดงเป็น Upcoming จนถึงวันนั้น เมื่อเลยวันสิ้นสุดจะย้ายไปที่ Closed missions เป็น Ended",
            "คุณจะได้รับแจ้งเมื่อผลงานได้รับอนุมัติ (แต้มเข้ากระเป๋าเงิน) หรือถูกส่งกลับพร้อมหมายเหตุ หลังถูกส่งกลับส่งใหม่ได้ และถอนผลงานได้จนกว่าจะได้รับอนุมัติ",
            "เควสต์รายวัน เช่น โพสต์หรือแสดงความคิดเห็นในฟีด แปลงไฟล์ อัปโหลดไฟล์ เขียนโน้ต ส่งข้อความในแชท หรือเล่นหมากฮอสจนจบ จะนับให้เองเมื่อคุณใช้แอป เมื่อทำครบให้กด Claim เควสต์จะเริ่มใหม่ทุกวันตอนเที่ยงคืน (เวลาประเทศไทย)",
            "มีไอเดียภารกิจ? กด ＋ Propose a mission ภารกิจจะเริ่มเมื่อผู้ดูแลระบบอนุมัติ ใส่วันที่ได้ตามต้องการ และใส่รูปเพื่อโปรโมต ซึ่งจะแสดงด้านบนของการ์ด คุณลบข้อเสนอได้จนกว่าจะได้รับอนุมัติ",
            "เป้าหมายรางวัลเป็นการ์ดที่แสดงสิ่งที่แต้มของคุณแลกได้ เช่น ตั๋วเที่ยว พร้อมรูปถ้ามี กด Make it my goal เพื่อติดตามว่าใกล้แค่ไหน ซึ่งจะแสดงด้านบนของหน้า เมื่อแต้มพอแล้วให้กด Exchange",
        ],
        "admin": [
            "เพิ่มภารกิจพร้อมรางวัล วันที่ และรูป (ไม่บังคับ) อนุมัติหรือส่งกลับผลงานและการรับเควสต์ที่ Needs your attention และอนุมัติหรือปฏิเสธภารกิจที่มีคนเสนอ",
            "เปลี่ยนวันที่ของภารกิจด้วย Change dates และปิด เปิดใหม่ หรือลบภารกิจจากการ์ด",
            "เปลี่ยนหรือลบรูปของภารกิจด้วย Change picture บนการ์ด",
            "เพิ่มรางวัลที่คนเก็บแต้มแลกได้ที่ Reward goals ด้วย ＋ New reward: ชื่อ รายละเอียด รูป ราคาเป็นแต้ม และจำนวนที่มี ปิดรางวัลได้จากการ์ด และเปิดกลับหรือลบได้ที่ กระเป๋าเงิน → Exchange",
            "เปลี่ยนหรือลบรูปของรางวัลด้วย Change picture บนการ์ด",
            "เพิ่มเควสต์รายวันพร้อมสิ่งที่ต้องทำ จำนวนครั้งต่อวัน และรางวัล และปิดหรือลบเควสต์ได้",
        ],
    },
    "support": {
        "title": "แจ้งซ่อม IT",
        "summary": "แจ้งปัญหาคอมพิวเตอร์ เครือข่าย เครื่องพิมพ์ หรือบัญชีผู้ใช้ และติดตามจนแก้ไขเสร็จ",
        "steps": [
            "กด ＋ Ask for help แล้วกรอกสามขั้นตอน: 1 ปัญหาและประเภท 2 ความเร่งด่วน (แต่ละตัวเลือกบอกความหมาย ตั้งแต่ Low: รอได้ ถึง Urgent: งานหยุดแล้ว) 3 สถานที่ รายละเอียด และรูปถ้าช่วยได้ เช่น ภาพหน้าจอข้อผิดพลาด แล้วกด Send to IT support",
            "ทุกงานได้หมายเลขตั๋ว เช่น IT-00042 แต่ละงานแสดงหมายเลข สถานะ ความเร่งด่วน เส้นความคืบหน้า (Received, In progress, Done) และตารางประเภทปัญหา สถานที่ ผู้แจ้ง เวลาที่แจ้ง และผู้ที่กำลังแก้ไข",
            "แท็บใช้เลือกงานที่จะดู: To do (รอและกำลังทำ), My requests, My jobs (งานที่คุณกำลังแก้), Done และ All งาน High และ Urgent มีขอบสีส้มหรือแดงและแสดงก่อน ใช้ช่องค้นหาและรายการประเภทและความเร่งด่วนเพื่อหางาน ตามหมายเลขตั๋ว ปัญหา สถานที่ หรือชื่อ",
            "คุณแก้ได้ไหม? กด Get job บนงานที่รออยู่ งานจะเป็นของคุณและผู้แจ้งจะได้รับแจ้ง กด Mark as done เมื่อแก้เสร็จพร้อมหมายเหตุสั้น ๆ ว่าทำอะไรไป หรือกด Hand back เพื่อให้คนอื่นรับแทน",
            "คุณจะได้รับแจ้งเมื่อมีคนรับงานของคุณและเมื่องานเสร็จ ถ้ายังใช้งานไม่ได้ ให้กด Still not working เพื่อเปิดงานใหม่ คุณลบงานของตัวเองได้จนกว่าจะมีคนรับ",
            "กด ✏️ Edit บนงานของคุณเพื่อแก้ปัญหา สถานที่ ความเร่งด่วน รายละเอียด หรือรูป ได้ตลอดจนกว่างานจะเสร็จ ผู้ที่กำลังแก้ไขจะได้รับแจ้ง",
            "เมื่อมีคนรับงานแล้ว กด 📄 PDF เพื่อดาวน์โหลดใบงานไว้พิมพ์หรือเก็บ: ตารางหัวข้อและคำตอบ (รองรับภาษาไทย) ตามด้วยรายละเอียดและรูป",
            "เมื่อเชื่อมต่อ Google Docs แล้ว กด 📝 Google Doc เพื่อสร้างใบงานเป็น Google Doc งานจะแสดง Open Google Doc และลิงก์ กด Copy link เพื่อวางในแชทหรืออีเมล ใครมีลิงก์ก็ดูได้ Google Doc เป็นรายงานสั้นตัวอักษรเล็ก: รายละเอียดงาน สิ่งที่ทำ รูปภาพ และช่องให้ทั้งสองฝ่ายลงชื่อ หลังมีการแก้ไขให้กด Update Google Doc: Doc เดิมจะอัปเดตและลิงก์คงเดิม",
            "เมื่อเชื่อมต่อ Google Docs แล้ว กด Make Google Sheet เหนือแท็บ เพื่อสร้าง Google Sheet เดียวที่รวมทุกงาน เรียงงานที่ต้องทำก่อน: หมายเลขตั๋ว ปัญหา สถานะ ความเร่งด่วน ผู้แจ้งและเวลา ผู้แก้ไข การเปลี่ยนแปลงล่าสุด และลิงก์ Google Doc กด Copy link เพื่อแชร์ ลิงก์จะคงเดิมและอัปเดตเองทุกครั้งที่งานเปลี่ยน กด Update Google Sheet เพื่อรีเฟรชทันที",
            "ใน Google Sheet แถวหัวตารางเป็นตัวหนาและติดอยู่ด้านบน และสถานะของแต่ละงานมีสี: เหลืองคือ Waiting ฟ้าคือ In progress เขียวคือ Done ความเร่งด่วนเป็นสีแดงสำหรับ Urgent ส้มสำหรับ High และเทาสำหรับ Low สีต้องเปิด Google Sheets API ในโปรเจกต์ Google Cloud เดียวกับ Drive API",
        ],
        "admin": [
            "ผู้ดูแลระบบได้รับแจ้งทุกงานใหม่ แก้ไขงานใดก็ได้ (แม้งานที่เสร็จแล้ว) ทำเครื่องหมายว่าเสร็จหรือส่งคืนงานใดก็ได้ และลบงานใดก็ได้",
            "การเปิดใช้ Google Docs ให้ไปที่ ตั้งค่า → Google Docs แล้วกรอก OAuth client ID และ secret จาก Google Cloud console (เปิด Google Drive API และ Google Sheets API สำหรับสีใน Google Sheet) และ refresh token สำหรับสโคป drive.file เช่นจาก OAuth 2.0 Playground ส่วน Drive folder ID ไม่บังคับ",
            "การขอ refresh token ใหม่ ให้ไปที่ ตั้งค่า → Google Docs → Refresh token: กด Sign in with Google กด Allow แล้ววาง authorization code (หรือที่อยู่ทั้งหมด) จาก OAuth 2.0 Playground แล้วกด Get refresh token หน้าจะแสดงว่า Google จะหยุดรับโทเค็นเมื่อใด (7 วันขณะที่แอป OAuth อยู่ในสถานะ Testing) และปุ่ม Test the connection ใช้ตรวจสอบ",
        ],
    },
    "games": {
        "title": "เกม: หมากฮอส",
        "summary": "เล่นหมากฮอสกับคอมพิวเตอร์หรือกับคนอื่น เดิมพันแต้ม หรือดูคนอื่นเล่น",
        "steps": [
            "เปิดเกมในเมนู ที่ Play the computer กด Easy, Medium หรือ Hard คุณเล่นฝ่ายขาวและเดินก่อน",
            "การเล่นกับคนอื่น ให้เลือกว่าห้องจะเปิดนานเท่าใดและเวลาต่อการเดินหนึ่งครั้ง ใส่แต้มเดิมพันถ้าต้องการ แล้วกด Create room เกมจะเริ่มเมื่อมีคนกด Join ที่ห้องของคุณ และคุณจะได้รับแจ้ง",
            "ถ้าไม่มีใครเข้าก่อนหมดเวลาห้อง ห้องจะปิดเองและคุณจะได้รับแจ้ง ระหว่างเกม ฝ่ายที่ต้องเดินจะเห็นนาฬิกานับถอยหลัง (⏱) ถ้าหมดเวลาจะแพ้เกมและเสียเดิมพัน",
            "เมื่อมีเดิมพัน ผู้เล่นทั้งสองลงแต้มเท่ากันตอนเริ่มเกม ผู้ชนะได้ทั้งหมด เสมอได้คืน การยอมแพ้จะเสียเดิมพัน",
            "บนกระดาน หมากที่เดินได้มีวงสีเขียว กดหมากแล้วกดจุดสีฟ้าที่จะไป ถ้ากินต่อหลายตัว ให้กดช่องที่ลงทีละช่อง",
            "ต้องกินเมื่อกินได้ และกินต่อไปเรื่อย ๆ ตราบที่ยังกินได้ หมากที่ถึงแถวสุดท้ายจะกลายเป็นฮอส เดินได้ไกลกี่ช่องก็ได้ และกินโดยลงช่องที่อยู่หลังหมากที่ถูกกินทันที",
            "ที่ Watch a game เปิดเกมใดก็ได้ที่กำลังเล่นเพื่อดูแบบสด",
        ],
        "admin": ["ผู้ดูแลระบบยกเลิกห้องที่กำลังรอผู้เล่นได้ทุกห้อง"],
    },
    "mediaz": {
        "title": "Mediaz: เครื่องเล่นเพลงและวิดีโอ",
        "summary": "เครื่องเล่นสไตล์ Winamp สำหรับเพลงและวิดีโอในไฟล์ บนอุปกรณ์ของคุณ หรือบน YouTube",
        "steps": [
            "เปิด Mediaz ในเมนู เพลย์ลิสต์แสดงเพลงและวิดีโอทุกไฟล์ในไฟล์ที่คุณเห็นได้ แยกตามโฟลเดอร์ กดรายการเพื่อเล่น",
            "ใช้ปุ่มก่อนหน้า เล่น หยุดชั่วคราว หยุด และถัดไป หรือปุ่ม Z, X, C, V และ B แบบ Winamp แป้นเว้นวรรคใช้หยุดชั่วคราว ลากแถบใต้จอแสดงผลเพื่อข้ามไปตำแหน่งใดก็ได้",
            "Shuffle (S) เล่นแบบสุ่ม และ Repeat (R) เล่นซ้ำเมื่อจบรายการ ระดับเสียง Shuffle และ Repeat จะจำไว้บนอุปกรณ์นี้",
            "วิดีโอแสดงในจอแสดงผล เพลงจะแสดงแถบสเปกตรัมที่เคลื่อนไหว ⛶ แสดงวิดีโอเต็มจอ",
            "Open from this device เพิ่มเพลงและวิดีโอจากคอมพิวเตอร์หรือโทรศัพท์ของคุณเข้าเพลย์ลิสต์ ไฟล์จะเล่นในเบราว์เซอร์และไม่ถูกอัปโหลด",
            "YouTube: พิมพ์คำใน Search YouTube หรือวางลิงก์ YouTube แล้วกด Search กดวิดีโอเพื่อเล่นทันที หรือกด ＋ เพื่อเพิ่มต่อท้ายเพลย์ลิสต์ ปุ่ม แป้น และแถบตำแหน่งเดิมใช้ควบคุมได้เหมือนกัน",
            "วิดีโอ YouTube เล่นในเครื่องเล่นของ YouTube เองในจอแสดงผล จึงต้องต่ออินเทอร์เน็ต บางวิดีโอเล่นนอก YouTube ไม่ได้ Mediaz จะแจ้งแล้วข้ามไป",
            "Mediaz เล่นได้ทุกอย่างที่เบราว์เซอร์เล่นได้: MP3, M4A/AAC, WAV, FLAC, OGG/Opus, MP4 และ WebM ได้เกือบทุกที่ ส่วน WMA, AVI หรือ MKV เล่นได้บนบางอุปกรณ์เท่านั้น ถ้าเล่นไม่ได้ Mediaz จะแจ้งแล้วข้ามไป",
        ],
    },
    "wallet": {
        "title": "กระเป๋าเงิน",
        "summary": "บัญชีแต้มของคุณ: ยอดคงเหลือ การฝาก การโอน การแลก และเศรษฐกิจเหรียญ",
        "steps": [
            "กระเป๋าเงินด้านล่างของเมนูแสดงแต้มของคุณ การ์ดบัญชีด้านบนแสดงยอดคงเหลือ และแต้มเข้าออกของเดือนนี้",
            "ใช้ปุ่ม Deposit, Transfer, Exchange และ History ใต้การ์ดเพื่อไปยังแต่ละส่วน",
            "Deposit: แต้มจะเข้าเมื่อผลงานภารกิจหรือเควสต์ได้รับอนุมัติ หรือเมื่อผู้ดูแลระบบฝากให้",
            "Transfer: เลือกคน ใส่จำนวน แล้วกด Send คนนั้นจะได้รับแจ้ง",
            "Exchange: กด Exchange บนรางวัลเพื่อแลกแต้มเป็นรางวัลนั้น ผู้ดูแลระบบจะเป็นผู้มอบให้",
            "Coin supply and demand แสดงจำนวนแต้มที่มีอยู่ทั้งหมด แต้มที่สร้างและใช้ไปใน 30 วันล่าสุด และกราฟ 14 วันล่าสุด",
            "หากไม่ต้องการให้แต้มแสดงในเมนู ให้ปิด \"Show my points next to Wallet\" ที่ ตั้งค่า → Notifications",
        ],
        "admin": [
            "ผู้ดูแลระบบฝากแต้มเข้ากระเป๋าเงินของใครก็ได้ หรือดึงคืน และเห็นยอดคงเหลือและประวัติของทุกคน",
            "ที่ Exchange เพิ่มรางวัลพร้อมรายละเอียด รูป ราคา และจำนวนที่มี และปิดหรือลบรางวัลได้ คุณจะได้รับแจ้งเมื่อมีคนแลก",
        ],
    },
    "notifications": {
        "title": "การแจ้งเตือน",
        "summary": "ข่าวเรื่องความคิดเห็น การถูกใจ การกล่าวถึง ภารกิจ แต้ม คำขอ เกม และงานแจ้งซ่อม IT",
        "steps": [
            "กระดิ่งด้านล่างของเมนูแสดงจำนวนที่ยังไม่อ่าน การแจ้งเตือนใหม่จะเด้งขึ้นขณะเปิดแอปด้วย",
            "กดการแจ้งเตือนเพื่อไปยังเรื่องนั้น ซึ่งจะทำเครื่องหมายว่าอ่านแล้ว",
            "ทำเครื่องหมายว่าอ่านแล้วหรือยังไม่อ่านทีละรายการ ทำเครื่องหมายว่าอ่านทั้งหมด หรือลบรายการที่อ่านแล้ว",
            "เลือกชนิดการแจ้งเตือนที่ต้องการ และปิดการเด้งขึ้นได้ที่ ตั้งค่า → Notifications",
        ],
    },
    "updates": {
        "title": "บันทึกอัปเดตและคำขอ",
        "summary": "ขอให้เปลี่ยนแปลง แจ้งปัญหา และอ่านสิ่งใหม่ในแต่ละเวอร์ชัน",
        "steps": [
            "เปิด New request เลือก Feature หรือ Problem เขียนหัวข้อสั้น ๆ และรายละเอียด แล้วกด Send request",
            "แต่ละคำขอแสดงสถานะ: Waiting, Sent to Claude, In progress หรือ Done คุณจะได้รับแจ้งเมื่อสถานะเปลี่ยน กรองรายการตามสถานะได้",
            "คำขอที่ Done จะแสดงเวอร์ชันที่มีการเปลี่ยนแปลง พร้อมลิงก์ไปยังบันทึกอัปเดต และหมายเหตุจาก Claude ว่าเปลี่ยนอะไรไป",
            "บันทึกอัปเดตด้านล่างแสดงทุกเวอร์ชัน เรียงจากใหม่ไปเก่า ช่องค้นหาหาได้ทั้งคำขอและบันทึกอัปเดต บันทึกของเวอร์ชันล่าสุดแสดงด้านบนของหน้าช่วยเหลือด้วย",
            "คำขอและบันทึกอัปเดตแสดงทีละหน้า ใช้เลขหน้าใต้แต่ละรายการ และ Show … per page เพื่อดู 5, 10, 20, 50 หรือทั้งหมด ระบบจะจำตัวเลือกของคุณไว้",
        ],
        "admin": [
            "ผู้ดูแลระบบเปลี่ยนสถานะคำขอ ลบคำขอ หรือกด Send to Claude เพื่อให้ระบบทำการเปลี่ยนแปลงให้อัตโนมัติ",
        ],
    },
    "settings": {
        "title": "ตั้งค่า",
        "summary": "โปรไฟล์ รหัสผ่าน การแจ้งเตือน และรูปลักษณ์ของแอป",
        "steps": [
            "Profile & password: เพิ่มรูปโปรไฟล์และคำแนะนำตัวสั้น ๆ และเปลี่ยนรหัสผ่าน หน้าโปรไฟล์ของคุณจะแสดงข้อมูลเหล่านี้พร้อมโพสต์ในฟีด",
            "Notifications: เลือกเรื่องที่ต้องการให้แจ้ง จะให้การแจ้งเตือนเด้งขึ้นหรือไม่ และจะแสดงแต้มข้างกระเป๋าเงินหรือไม่",
            "Appearance: เลือก Light, Dark หรือ Match my device และภาษา: ไทย (ภาษาหลัก), English, ລາວ (ลาว), 中文 (จีน), Русский (รัสเซีย), Español (สเปน) หรือ Latina (ละติน) ทั้งสองอย่างใช้กับทุกที่ที่คุณลงชื่อเข้าใช้",
        ],
        "admin": [
            "Users & sign-up: เพิ่มผู้ใช้ อนุมัติบัญชีใหม่ ตั้งใครเป็นผู้ดูแลระบบ ตั้งรหัสผ่าน และเลือกว่าใครสมัครได้",
            "Chat AI และ Telegram bot: AI ที่อยู่เบื้องหลังแชท การทดสอบการเชื่อมต่อ บันทึกข้อผิดพลาดของคำตอบที่ล้มเหลว และบอตสำหรับแชทผ่าน Telegram",
            "Google Docs: เชื่อมบัญชี Google เพื่อให้แจ้งซ่อม IT แชร์ใบงานเป็น Google Docs พร้อมลิงก์ให้คัดลอก",
            "Announcements: ข้อความที่ลอยอยู่ด้านบนของทุกหน้า มีสีตามความสำคัญ",
            "Activity log: สิ่งที่ผู้ใช้ทำในแอป กรองตามคนหรือชนิดได้ System & backups: ตรวจสอบระบบทุก 15 นาที (คุณจะได้รับแจ้งเมื่อมีสิ่งที่ต้องดูแล) สำรองฐานข้อมูลให้ดาวน์โหลดหรือสร้างทันที และกำหนดความถี่และจำนวนที่เก็บสำรองไว้",
            "Server: ที่เก็บไฟล์ ฐานข้อมูล และเวอร์ชัน ค่าเหล่านี้เปลี่ยนได้ในไฟล์ของเซิร์ฟเวอร์",
            "System dashboard: Docker (หน่วยความจำและ CPU ของคอนเทนเนอร์ และสถานะของฐานข้อมูล Redis การสำรองข้อมูล และ Telegram bot) พื้นที่ว่างของแต่ละดิสก์ โหลด CPU หน่วยความจำ อุณหภูมิ และแหล่งจ่ายไฟของเซิร์ฟเวอร์ กด Test speed เพื่อจับเวลาดิสก์ ฐานข้อมูล และ Redis และ Test network เพื่อวัดความเร็วดาวน์โหลดจากเซิร์ฟเวอร์มายังอุปกรณ์ของคุณ",
        ],
    },
}

# Patch notes, newest first. Add an entry for every change, and update HELP_TOPICS (above) to match.
UPDATE_LOG = [
    {
        "version": "1.81.0",
        "date": "2026-12-03",
        "changes": [
            "IT support Google Docs are now a tidy job report (request #55: edit and update the support Google Doc, small fonts and a layout fit for IT support).",
            "The report uses small print and fits more on a page: a header with the ticket number, the job details in a compact table, the details and what was done, the picture, and lines for the person who asked and the IT staff to sign.",
            "Update Google Doc now brings the same Doc up to date instead of making a new one, so the link you shared keeps working.",
        ],
    },
    {
        "version": "1.80.0",
        "date": "2026-12-02",
        "changes": [
            "New on Convert: Text to speech (MP3) reads Thai or English text aloud and saves it as an MP3 (request #54: upgrade Convert with text to speech to MP3).",
            "Type or paste up to 5,000 characters, or choose a .txt file. Pick Thai or English and normal or slow speed.",
            "Listen to the result right on the page, or download the MP3. It shows in your Conversion log like other conversions.",
        ],
    },
    {
        "version": "1.79.0",
        "date": "2026-12-02",
        "changes": [
            "Songs and videos in Files (MP3, MP4 and more) now play right in the Details panel (request #53: upgrade Files for media files).",
            "Public songs and videos get a play link, like /down/play/sound.mp3: ⋮ → Copy play link, or Copy in Details.",
            "Anyone on the network can open a play link in a browser or a player such as VLC, even on a PC that isn't signed in. Private files never get a link.",
        ],
    },
    {
        "version": "1.78.0",
        "date": "2026-11-30",
        "changes": [
            "Help is now in Thai: every topic, step and note for administrators, plus the page's headings and buttons.",
            "Help follows your language under Settings → Appearance → Language. Thai is the main language; the other languages still show the English help for now.",
            "Button and menu names that are still English on the pages stay English in the Thai help, so you can find them.",
        ],
    },
    {
        "version": "1.77.0",
        "date": "2026-11-30",
        "changes": [
            "Administrators can get a new Google refresh token inside the app, like the OAuth 2.0 Playground (request #52: OAuth 2.0 Playground to update the refresh token of the support system).",
            "Settings → Google Docs → Refresh token: press Sign in with Google, press Allow, paste the authorization code and press Get refresh token. It is saved and used straight away.",
            "The page shows when the token was saved and when Google stops accepting it (7 days while the OAuth app is in Testing), and Test the connection checks it.",
        ],
    },
    {
        "version": "1.76.0",
        "date": "2026-11-25",
        "changes": [
            "Pictures in Files show a small preview instead of an icon, in the list and the grid (request #51: upgrade Files to show a mini image for pictures and the file's details).",
            "New ⋮ → Details on every file and folder: a panel with a bigger preview and the type, size, picture size, date taken and camera, last modified, folder, owner, who can see it and downloads.",
            "Previews are made once on the server and don't count as downloads. Other people's private pictures stay hidden.",
        ],
    },
    {
        "version": "1.75.0",
        "date": "2026-11-23",
        "changes": [
            "Mediaz can search YouTube and play its videos (request #50: upgrade Mediaz to use and search YouTube and play).",
            "Type words or paste a YouTube link under YouTube, then press a video to play it or ＋ to add it to the playlist.",
            "YouTube videos play in the display and work with the same play, pause, stop, next, position and volume controls as your own songs.",
        ],
    },
    {
        "version": "1.74.0",
        "date": "2026-11-18",
        "changes": [
            "New Mediaz page in the menu: a music and video player in the style of Winamp (request #48: add a menu named Mediaz to play media files like Winamp).",
            "It lists every song and video in Files that you can see, with play, pause, stop, previous and next (also the keys Z, X, C, V and B), a position bar, volume, shuffle, repeat and search.",
            "Videos play in the display and songs show moving spectrum bars. Open from this device plays your own files without uploading them.",
            "It plays every format your browser can, such as MP3, M4A, WAV, FLAC, OGG, Opus, MP4 and WebM. Files also know more audio and video types now, such as Opus, WMA, MPEG and 3GP.",
        ],
    },
    {
        "version": "1.73.0",
        "date": "2026-11-10",
        "changes": [
            "The IT support Google Sheet now colors each job's status the standard way (request #47: upgrade support system, Google Sheet highlight color status for standard).",
            "Status is yellow for Waiting, blue for In progress and green for Done. How urgent is red for Urgent, orange for High and gray for Low.",
            "The header row is bold and gray and stays at the top while you scroll. The colors need the Google Sheets API turned on next to the Drive API.",
        ],
    },
    {
        "version": "1.72.0",
        "date": "2026-11-10",
        "changes": [
            "IT support can keep a to-do list in a Google Sheet (request #46: upgrade support to use a Google Sheet to list to-dos, showing time, status and the Google Doc link for each job).",
            "Press Make Google Sheet above the IT support tabs. The sheet lists every job, to do first, with its ticket, status, urgency, who asked and when, who is fixing it, the last change and its Google Doc link.",
            "The sheet keeps the same link, with a Copy link button, and updates by itself whenever a job changes. Update Google Sheet refreshes it now.",
        ],
    },
    {
        "version": "1.71.0",
        "date": "2026-11-10",
        "changes": [
            "Files shows progress when you upload and download (request #44: upgrade files to have progress when uploading and downloading).",
            "A Transfers panel in the bottom right shows each upload and download with a progress bar, how much is done (for example 45% · 12.3 MB of 27.0 MB) and a Cancel button.",
            "Downloads bigger than 1 GB still use the browser's own download, which shows its own progress.",
        ],
    },
    {
        "version": "1.70.0",
        "date": "2026-11-05",
        "changes": [
            "IT support job sheets can be shared as Google Docs (request #43: upgrade support to use Google Docs, make a Google Doc when exporting the PDF and share a link to copy).",
            "Once someone has got a job, press 📝 Google Doc next to 📄 PDF. The job then shows Open Google Doc and its link with a Copy link button; anyone with the link can view it.",
            "Administrators connect a Google account under the new Settings → Google Docs. Until then the button is hidden.",
        ],
    },
    {
        "version": "1.69.0",
        "date": "2026-11-05",
        "changes": [
            "The IT support page looks like a standard helpdesk (request #42: upgrade the UX/UI of support to be orderly and standard for taking IT support jobs, and responsive).",
            "Every job has a ticket number like IT-00042, a progress line (Received, In progress, Done) and a tidy table of the kind of problem, where, who asked, when and who is fixing it.",
            "Find jobs with a search box and filters for the kind of problem and how urgent it is. Asking for help is now three numbered steps, and each urgency says what it means.",
            "Works well on phones: the filters, job cards, urgency choices and buttons rearrange to fit small screens.",
        ],
    },
    {
        "version": "1.68.1",
        "date": "2026-11-05",
        "changes": [
            "The IT support job sheet PDF prints cleanly (request #41: edit PDF IT support, the table and letters were drawn on top of each other).",
            "Labels such as Status, Where and Asked by now sit in their own column, so they no longer overlap the answers next to them.",
        ],
    },
    {
        "version": "1.68.0",
        "date": "2026-11-05",
        "changes": [
            "IT support jobs can be edited (request #40: upgrade support, edit Ask IT support for help and export a PDF when a job is taken). Press ✏️ Edit to change the problem, place, urgency, details or picture.",
            "You can edit your own job until it's done, and administrators can edit any job. Whoever is working on it is told about the change.",
            "Once someone presses Get job, a 📄 PDF button downloads a job sheet with the job's details, who asked, who is fixing it and the picture, ready to print.",
        ],
    },
    {
        "version": "1.67.0",
        "date": "2026-11-04",
        "changes": [
            "Files now looks and works like Google Drive (request #39: upgrade Files with a design like Google Drive that works on any screen).",
            "A ＋ New button makes folders and uploads files or folders straight away, and you can drag files onto the page to upload them.",
            "Search finds files in every folder below the one you are in; filter by type or Owned by me, and sort by name, date or size.",
            "Switch between a list and a grid of cards, with a ⋮ menu on each item for download, sharing, rename and delete. On phones it fits the small screen.",
        ],
    },
    {
        "version": "1.66.0",
        "date": "2026-10-30",
        "changes": [
            "Thai checkers rooms now have clocks (request #38: upgrade games, give rooms a time to stop and games a time for each move).",
            "When you create a room, choose how long it stays open (5 minutes to 1 hour). If nobody joins in time, it closes by itself and you're told.",
            "Choose the time for each move too (30 seconds to 5 minutes, or no limit). The player to move sees a countdown, and running out of time loses the game and the bet.",
        ],
    },
    {
        "version": "1.65.0",
        "date": "2026-10-30",
        "changes": [
            "You can add a picture when you ask IT support for help (request #37: add a picture to Ask IT support for help), like a screenshot of an error or a photo of the problem.",
            "The picture shows on the job's card for whoever takes the job; tap it to see it full size.",
            "Pictures can be JPG, PNG, GIF, WebP or iPhone HEIC up to 25 MB. Location data is removed, and the picture is deleted when the job is removed.",
        ],
    },
    {
        "version": "1.64.0",
        "date": "2026-10-30",
        "changes": [
            "Help is brought up to date with the latest version (request #36: update help with the latest data).",
            "New What's new card at the top of Help: it lists the changes in the newest version, with a link to all the patch notes on the Update log.",
            "Getting started now mentions IT support and Games, daily quests include finishing a game of Thai checkers, and Notifications mentions game and IT support news.",
        ],
    },
    {
        "version": "1.63.0",
        "date": "2026-10-30",
        "changes": [
            "New System dashboard for administrators under Settings (request #35: a dashboard to check the system: Docker, HDD, speed and power). It shows each part as OK, Warning or Problem at a glance.",
            "Docker shows the container's memory and CPUs and whether the database, Redis, backups and Telegram bot are working; Disks shows how full each disk with the app's data is.",
            "Test speed times writing and reading a file on the shared files disk, the database and Redis; Test network measures how fast your device downloads from the server.",
            "Power & load shows the CPU load, memory, how long the server has been on, and its temperature, battery or UPS when the computer reports them.",
        ],
    },
    {
        "version": "1.62.0",
        "date": "2026-10-30",
        "changes": [
            "New IT support page (request #34: add task jobs for IT support, so support people can get jobs, with a responsive design). Find it as Support in the menu.",
            "Anyone can ask for help with a computer, network, printer, account or other problem, choosing how urgent it is and where it is. Administrators are told about each new job.",
            "Whoever can fix it presses Get job, then Mark as done with a note on what they did. The person who asked is told at each step and can press Still not working to reopen it.",
            "Tabs show To do, My requests, My jobs, Done and All, and the cards and buttons fit phones as well as computers.",
        ],
    },
    {
        "version": "1.61.0",
        "date": "2026-10-20",
        "changes": [
            "Clearer Chat AI errors when the local AI server refuses the API key (request #33: check and update Chat AI). The message now says whether no key is saved, the key is wrong or expired, or the key isn't allowed to use the API or model, and includes the server's own reason.",
            "An API key pasted with \"Bearer \" in front of it is now cleaned up when saved on the Settings page, instead of being refused or sent twice.",
            "Help explains how to fix a rejected key: make a new one on the AI server, save it, then press Test now.",
        ],
    },
    {
        "version": "1.60.0",
        "date": "2026-10-20",
        "changes": [
            "Settings → Chat AI has an Error log (request #32: check and upgrade the Chat AI, save a log of errors). Every reply that fails on the Chat page, in Telegram or in a test is saved with the time, the AI and model, and the technical cause, for 90 days. Administrators can clear it.",
            "New Test now button on Settings → Chat AI: it sends a short message with the saved settings and shows the answer and how long it took, or why it failed.",
            "Claude upgrades: the Effort setting adds Extra high and Max, a model name that doesn't exist now says so clearly, and the safety fallback is only used with models that support it, so Claude Haiku 5.5 and older models no longer fail.",
        ],
    },
    {
        "version": "1.59.0",
        "date": "2026-10-20",
        "changes": [
            "Files now belong to the person who uploaded them (request #31: upgrade Files so files belong to users, can be private or public, and show a download count). Each file shows who uploaded it.",
            "When you upload, choose Public (everyone can see and download) or Private (only you and administrators). Make private and Make public change it later; private files are also left out of other people's folder ZIPs.",
            "Each file shows how many times it has been downloaded.",
            "Only the person who uploaded a file, or an administrator, can rename, replace or delete it. Files from before this update stay open to everyone, as before.",
        ],
    },
    {
        "version": "1.58.0",
        "date": "2026-10-16",
        "changes": [
            "New installation guide, install.md, in the project folder (request #30: create file install.md that Claude or other AI models can follow to set up the project).",
            "It goes step by step from requirements to the first administrator account, with a check after each step, plus everyday commands and fixes for common problems.",
            "Help → Getting started now points administrators to the guide.",
        ],
    },
    {
        "version": "1.57.0",
        "date": "2026-10-15",
        "changes": [
            "New Games page with Thai checkers (หมากฮอส) (request: a mini game with a computer player at three levels, rooms to play other people, and watching games). Find it as Games in the menu.",
            "Play the computer at Easy, Medium or Hard, or create a room and play someone here. The board updates by itself, shows the last move, and only lets you make legal moves, including compulsory and multiple captures.",
            "Bet points on a game between two people (request: bet coins): both players put in the same amount when the game starts, the winner takes it all, a draw gives it back. Bets and winnings show in the Wallet history.",
            "Anyone can watch a game that's being played, live. Finishing a game also counts for a new daily quest, Finish a game of Thai checkers.",
        ],
    },
    {
        "version": "1.56.0",
        "date": "2026-10-15",
        "changes": [
            "The Help page is brought up to date with the latest version (request #28: update help to the last version).",
            "Getting started now explains choosing a language and finding Help. Feed, Notes, Convert, Missions, Notifications, the Update log and Settings gained steps they were missing, such as mission dates, withdrawing work, PDF editor undo and watermarks, and backup schedules.",
        ],
    },
    {
        "version": "1.55.0",
        "date": "2026-10-15",
        "changes": [
            "The app can now be shown in other languages (request #27: support Thai as the main language plus English, Lao, Chinese, Russian, Spanish and Latin). Choose yours under Settings → Appearance → Language.",
            "Thai is the main language: it is used until you pick another. Your choice applies wherever you sign in.",
            "The side menu, the top bar (notifications, wallet, settings, log out) and the language picker are translated so far. The rest of the pages are still in English and will be translated a few at a time.",
        ],
    },
    {
        "version": "1.54.0",
        "date": "2026-10-15",
        "changes": [
            "The Feed has a dashboard at the top (request #26: upgrade the Feed UX/UI with a modern macOS look and a dashboard showing the wallet and missions). A wallet card shows your balance, this month's points in and out and your reward goal.",
            "A missions card next to it shows how many missions you can still do, how many of today's quests are done, and the next few missions with their reward and days left.",
            "The Feed has a fresher macOS look: a soft tinted background, frosted side cards and rounder cards with gentle shadows. On phones the dashboard cards stack in one column.",
        ],
    },
    {
        "version": "1.53.0",
        "date": "2026-10-15",
        "changes": [
            "The Feed is now the home page (request #25: make the home page the Feed and move the Files icon down to where the Feed was). Signing in and the logo at the top of the menu take you to the Feed.",
            "Files moved down to the second icon in the menu, below Feed, and now lives at /files. Old links to folders still open them.",
        ],
    },
    {
        "version": "1.52.0",
        "date": "2026-10-15",
        "changes": [
            "Rewards can have a picture (request #22: add a picture to a new reward and show it as a card). Choose one under ＋ New reward on the Missions page or Add an offer in Wallet → Exchange; you see it before adding.",
            "The picture shows across the top of the reward's card, on both Reward goals and Exchange.",
            "Administrators can change or remove a reward's picture with Change picture on its card. Deleting a reward deletes its picture.",
        ],
    },
    {
        "version": "1.51.0",
        "date": "2026-10-15",
        "changes": [
            "New Reward goals on the Missions page (request #21: set goals to exchange points for rewards such as travel tickets). Each reward shows its price, details and a bar of how many of the points you already have.",
            "Press Make it my goal on a reward to save for it: the top of the page shows how close you are, and the card says how many more points you need.",
            "When you have enough points, press Exchange right on the card. Reaching your goal clears it so you can pick the next one.",
            "Administrators add rewards, with details such as a trip's dates, from the Missions page or Wallet → Exchange.",
        ],
    },
    {
        "version": "1.50.0",
        "date": "2026-10-15",
        "changes": [
            "The Update log comes in pages (request #20: pagination you can adjust). Requests and patch notes each show 10 at a time, with page numbers and Previous / Next under the list.",
            "Choose how many to show with Show … per page: 5, 10, 20, 50 or All. Your choice is remembered next time.",
            "Searching, filtering requests and changing a request's status keep you on the page you were on.",
        ],
    },
    {
        "version": "1.49.0",
        "date": "2026-10-15",
        "changes": [
            "Notes can be pinned (request #19: pin notes and search for text inside a note). The pin button at the top keeps a note at the top of the list under Pinned until you unpin it.",
            "New Find in note: press the magnifier or ⌘F / Ctrl-F and type to highlight every match in the open note, with a match count. Enter or the arrows jump to the next and previous match.",
            "Opening a note from the list search highlights the words you searched for inside it.",
        ],
    },
    {
        "version": "1.48.0",
        "date": "2026-10-15",
        "changes": [
            "Missions can have a picture to promote them (request: add a picture when proposing a mission). Choose one when you add or propose a mission; it shows across the top of the mission's card, and you see it before sending.",
            "Pictures can be JPG, PNG, WebP, GIF or iPhone HEIC up to 25 MB. They're resized for the page, and location data is removed.",
            "Administrators can change or remove a mission's picture with Change picture on its card. Deleting a mission deletes its picture.",
        ],
    },
    {
        "version": "1.47.0",
        "date": "2026-10-15",
        "changes": [
            "The Wallet looks like a bank dashboard: an account card with your balance and this month's money in and out, and big Deposit, Transfer, Exchange and History buttons (request #18: upgrade the wallet to look like a trustworthy bank).",
            "New Exchange: administrators offer rewards for points, and anyone can trade their points for one. Administrators are notified to hand it over.",
            "New coin supply and demand panel: points in circulation, how many were created and used up in the last 30 days, how often they change hands, and a 14-day chart with a plain reading of the balance.",
        ],
    },
    {
        "version": "1.46.0",
        "date": "2026-10-14",
        "changes": [
            "New Help page in the side menu that teaches how to use every part of the app (request #17: a help page for learning the whole system, kept up to date with every update).",
            "Each part (Files, Feed, Notes, Chat, Convert, Missions, Wallet, Notifications, the Update log and Settings) has a card with step-by-step instructions, a link to open it, and what administrators can do there.",
            "The Help page is updated together with every new version, and shows which version it covers.",
        ],
    },
    {
        "version": "1.45.1",
        "date": "2026-10-14",
        "changes": [
            "Settings moved from the main menu to the bottom of the side menu, next to Log out, with your profile and Wallet (request: move the Settings menu near Log out).",
        ],
    },
    {
        "version": "1.45.0",
        "date": "2026-10-14",
        "changes": [
            "The menu moved to a bar down the left side of every page, with an icon and a short name for each part of the app (request #16: icon menu on the left, light / dark mode in Settings). On phones it runs across the top as icons.",
            "Notifications, your profile, Wallet with your points, and Log out sit at the bottom of the side menu.",
            "New Settings → Appearance: choose Light, Dark or Match my device. Your choice applies to every page wherever you sign in.",
        ],
    },
    {
        "version": "1.44.0",
        "date": "2026-10-14",
        "changes": [
            "The Missions page has a new card design (request: use cards for the Missions UI). Summary tiles at the top show open missions, today's quests and what's waiting.",
            "Daily quests are cards with an icon, the reward, a progress bar and the Claim button. Missions are cards in a grid with their status, reward, dates and days left; submitting work and the list of submissions open inside the card.",
            "Administrators get a Needs your attention area with work and quest rewards to approve side by side. The page fits phones with one card per row.",
        ],
    },
    {
        "version": "1.43.0",
        "date": "2026-10-14",
        "changes": [
            "Wallet moved to the right of the top bar, just before Log out (request #15: move the Wallet menu).",
            "The Wallet link shows how many points you have in small type, such as \"🪙 1,250\".",
            "To hide your points from the top bar, turn off \"Show my points next to Wallet\" under Notifications in Settings.",
        ],
    },
    {
        "version": "1.42.0",
        "date": "2026-10-14",
        "changes": [
            "Missions can have a start date and an end date (request: dates for missions). Both are optional, and people proposing a mission can suggest them too.",
            "Before the start date a mission shows as Upcoming with how many days until it starts; work can be submitted from the start date. After the end date it moves to Closed missions as Ended.",
            "Open missions show their dates and how long is left, such as \"3 days left\" or \"Last day today\". Administrators can change a mission's dates at any time with Change dates.",
        ],
    },
    {
        "version": "1.41.0",
        "date": "2026-10-14",
        "changes": [
            "Daily quests on the Missions page (request: daily quests such as posting on the Feed once a day or converting a file, with points approved by an administrator). Administrators set what to do, how many times a day, and the reward.",
            "Quests can be: post on the Feed, comment on a Feed post, convert a file, upload files to Network Files, write a note, or send a message in Chat. Progress fills in by itself as you use the app, and starts again every day at midnight (Thailand time).",
            "When a quest is done, press Claim. An administrator approves it (or declines it with a note), then the points go to your wallet. Administrators can also make a quest pay straight away. Each quest can be claimed once a day.",
            "The Activity log in Settings now also shows Feed posts and comments, conversions and uploads, and can be filtered by them.",
        ],
    },
    {
        "version": "1.40.0",
        "date": "2026-10-14",
        "changes": [
            "Anyone can now propose a mission on the Missions page (request: missions added by users and approved by an administrator). Administrators' own missions still start right away.",
            "Proposed missions wait under Proposed missions, where an administrator approves them, setting the reward in points, or declines them with a note. The person who proposed it is notified either way, and everyone is told when it's approved.",
            "Until it's approved, a proposed mission is seen only by the person who proposed it and by administrators, and no work can be submitted for it. People can remove their own proposal until it's approved.",
        ],
    },
    {
        "version": "1.39.0",
        "date": "2026-10-14",
        "changes": [
            "One look across the whole app, modeled on the latest macOS (request #14: a uniform interface using macOS as the UX/UI standard).",
            "Every page now shares the macOS system colors, font and shapes: a translucent top bar, rounded cards with soft shadows, blue accent buttons and macOS focus rings.",
            "Dark Mode follows your device setting on every page, not only Notes and Chat.",
            "Notes and Chat use the same blue accent as the rest of the app. Pages in the PDF editor stay white so documents look as they will print.",
        ],
    },
    {
        "version": "1.38.0",
        "date": "2026-10-14",
        "changes": [
            "Announcements (request #13: floating text above the interface, with colors for importance). Administrators write them under Settings → Announcements.",
            "Each announcement has a level with its own color: Information (blue), Good news (green), Important (amber) or Urgent (red).",
            "Turned-on announcements float at the top of every page with the text scrolling across. Anyone can close one with ✕; it stays closed on that device.",
            "Administrators can turn an announcement off and on again, or delete it.",
        ],
    },
    {
        "version": "1.37.0",
        "date": "2026-10-14",
        "changes": [
            "New Wallet page with points (request #12: a reward wallet for depositing and transferring funds). Everyone sees their balance and a history of every change to it.",
            "Administrators deposit points into anyone's wallet, or take them back, and see everyone's balance. Anyone can send points from their own wallet to another person, who is notified.",
            "Missions can now have a reward: when an administrator approves someone's work, the reward goes straight into their wallet.",
            "Wallet alerts can be turned off under Notifications in Settings like the other kinds.",
        ],
    },
    {
        "version": "1.36.0",
        "date": "2026-10-14",
        "changes": [
            "New Missions page (request #11: a mission system with tasks submitted and approved by the administrator). Administrators set missions with a title and details, and everyone is notified.",
            "Anyone can submit their work for an open mission. Administrators see it under Waiting for approval and approve it or send it back with a note; the person is notified either way and can submit again after a send-back.",
            "People see only their own submissions; administrators see everyone's. Work can be withdrawn until it's approved, and administrators can close, reopen or delete a mission.",
            "Mission alerts can be turned off under Notifications in Settings like the other kinds.",
        ],
    },
    {
        "version": "1.35.0",
        "date": "2026-10-14",
        "changes": [
            "The Convert page now has a Conversion log (request #10: a log for Convert files that users and administrators can delete from). It lists each conversion with the time, the tool, the file names and the result, or why it failed.",
            "Each person sees only their own conversions and can delete single entries or clear their whole log. Administrators see everyone's conversions and can delete any entry or clear the log for everyone.",
            "Only file names are kept, never the files, and entries are removed automatically after a year.",
        ],
    },
    {
        "version": "1.34.0",
        "date": "2026-10-14",
        "changes": [
            "Notes and Chat are now private: each person sees only their own notes and chats (request: separate notes and chat for each user). Notes and chats from before this update, which everyone shared, now belong to the first administrator.",
            "New Settings category for administrators, Activity log: who added, changed or deleted a note (with its title), and who sent a chat message (with the start of the message) or deleted a chat. Filter by person, by Notes or Chat, or search. Entries are kept for a year.",
            "The Notes and Chat pages say that only you can see your notes and chats, and what administrators can see in the log.",
            "Telegram bot chats belong to the first administrator and appear on their Chat page. Deleting an account also deletes that person's notes and chats.",
        ],
    },
    {
        "version": "1.33.0",
        "date": "2026-10-14",
        "changes": [
            "New Settings category, System & backups, for administrators (request: automatic system checks and backups in Settings).",
            "The server checks itself every 15 minutes: the database, Redis, disk space, and whether the latest backup is recent and worked. Administrators are notified when something needs attention and again when it's fixed. Check now runs the checks at once.",
            "The database backups are listed with their age and size, and each can be downloaded. Back up now makes a new one within a minute.",
            "The backup schedule (how often, and how many backups to keep) can be changed on the same page.",
        ],
    },
    {
        "version": "1.32.0",
        "date": "2026-10-14",
        "changes": [
            "Administrators can send a request to Claude from the Update log page with the new Send to Claude button (request: check requests automatically and send them to Claude to process).",
            "The server checks every 5 minutes. Claude makes the change, adds its entry to this log, and checks that everything still works. The app is then updated and the request marked Done with the version that has it, and the person who asked is notified.",
            "Each request shows a note from Claude: what was changed, or why it couldn't be done, in which case it goes back to Waiting.",
            "Only administrators can send requests to Claude. Other people's requests wait until an administrator sends them.",
        ],
    },
    {
        "version": "1.31.0",
        "date": "2026-10-14",
        "changes": [
            "The database is backed up automatically to the backups folder on the server computer, outside Docker (request: database backups the system can use after a restart). A backup is made each time the server starts and then every 6 hours, and the newest 28 are kept (about a week).",
            "If the database is ever lost, for example after Docker is reset, it is filled from the newest backup when it starts again, so accounts, notes, posts, comments and settings come back. Feed photos and videos are stored separately and are not part of these backups.",
            "An administrator can also go back to any saved backup with scripts/db-restore.sh. The current data is saved first.",
            "The app now starts by itself when the server computer is turned on and signs in, so it's available again without anyone opening Docker (request: start Network Files at boot).",
        ],
    },
    {
        "version": "1.30.0",
        "date": "2026-10-12",
        "changes": [
            "Settings is organised into categories, with a menu on the left (request: tidy up the Settings page). Personal: Profile & password, Notifications. Administration (administrators only): Users & sign-up, Chat AI, Telegram bot, Server.",
            "Everyone can now open Settings for their own profile, password and notification choices. The overview shows each category's state at a glance, such as accounts waiting for approval or whether Telegram is connected. On phones the overview is the menu.",
            "Profiles: add a profile photo (cropped to a square, location data removed) and a few words about yourself. Each member has a profile page with their posts in a grid.",
            "Notification choices: turn off the kinds you don't want (new posts, comments, likes, mentions, requests) and the pop-ups.",
            "Users: approve sign-ups at the top, make someone an administrator or remove it, and manage each account from one Manage button.",
            "New Feed design for PC and phones, in the style of Instagram and Facebook (request: new Feed look). Members are on the right on a PC and in a row at the top on phones and tablets.",
            "Photos swipe sideways with dots and arrows. Double-tap a photo to like it, or tap it to view it full size. Likes show who liked the post.",
            "The new-post box grows as you write. You can drag photos onto it or paste them, remove a photo before posting, and on phones jump to it with the round + button.",
            "Comments are sent without reloading the page, with Reply to mention someone. Long posts fold with See more. You can edit your own posts and copy a link to any post. Older posts load as you scroll.",
            "Fixed the Telegram bot sometimes failing to start after an upgrade, when it and the web app tried to update the database at the same moment.",
        ],
    },
    {
        "version": "1.29.0",
        "date": "2026-10-12",
        "changes": [
            "Feed: share posts with text, photos and videos with everyone who uses the app, then like and comment on them (request: a Facebook-style feed).",
            "Photos (JPG, PNG, GIF, WebP and iPhone HEIC) up to 25 MB and videos (MP4, MOV, WebM) up to 500 MB, up to 10 per post, with a progress bar while uploading. Videos can be played and skipped through.",
            "Type @name in a post or comment to mention someone. Links in posts open in a new tab. You can delete your own posts and comments, and comments on your posts.",
            "Notifications: a bell in the top bar shows how many are unread, and new ones pop up while the app is open. You're told about comments, likes, mentions, new posts, new members, and changes to your requests.",
            "The Notifications page lists them with unread ones highlighted. Opening one marks it as read; you can also mark one as read or unread, mark all as read, or remove the read ones.",
            "Sign-up: people can create their own account from the sign-in page (request: a sign-up system). By default an administrator approves each new account on Settings, and is notified when someone signs up. Sign-up can also be open to everyone or turned off.",
        ],
    },
    {
        "version": "1.28.0",
        "date": "2026-10-12",
        "changes": [
            "Sign-in: everyone now signs in with a username and password before using the app (request: a simple user login).",
            "The first visit creates the administrator account. Administrators add people, set new passwords, and remove accounts on the Settings page.",
            "Settings is for administrators only. Everyone can change their own password by clicking their name at the top.",
            "Passwords are stored as salted hashes, and after 8 wrong passwords sign-in pauses for 10 minutes.",
            "Your name and a Log out button are in the top bar. The Telegram bot works as before.",
        ],
    },
    {
        "version": "1.27.0",
        "date": "2026-10-12",
        "changes": [
            "The Update log page now takes requests: ask for a new feature or report a problem, with an optional name.",
            "Every request shows its status (Waiting, In progress, Done), and the list can be filtered by status.",
            "When a request is marked Done, it records the app version that has the change, with a link to its patch notes.",
            "Search on this page finds requests as well as patch notes.",
        ],
    },
    {
        "version": "1.26.1",
        "date": "2026-10-12",
        "changes": [
            "Deleting or renaming a file that is already gone (a double click, Reload, or a change from another device) no longer shows a Not Found page: you go back to the folder with a short note.",
            "The Delete button turns off after the first click, and Back or Reload after a delete no longer sends it again.",
        ],
    },
    {
        "version": "1.26.0",
        "date": "2026-10-12",
        "changes": [
            "PDF to Word keeps charts: bar, line and pie charts drawn in the PDF come out as pictures with their labels, instead of scattered numbers.",
            "Bullet lists stay bullet lists, instead of being squeezed into narrow table columns.",
            "Linked text (such as underlined links) no longer disappears from the Word file.",
            "Tables keep their real column widths.",
            "Scanned Thai: fewer stray spaces inside words (ขั บ → ขับ), tick boxes with broken outlines come back as ☐, and nearby lines are no longer joined by mistake. The sample form now reads 96.6% right.",
        ],
    },
    {
        "version": "1.25.0",
        "date": "2026-10-12",
        "changes": [
            "Much more accurate PDF to Word for scanned Thai documents: a scanned driving licence form went from about 62% to 96% of characters right.",
            "Thai tone marks and upper vowels are no longer lost (เรียน, ชั่วคราว, อื่น ๆ come out whole), and the junk lines they used to leave are gone.",
            "Dotted fill-in lines on forms are no longer read as long strings of numbers; they come back as dotted lines you can type on.",
            "Tick boxes and circles on forms come back as ☐ and ○.",
            "Words standing alone between fill-in lines (such as สัญชาติ) are found, and English inside Thai text stays correct.",
            "Uses Tesseract's most accurate Thai and English models.",
        ],
    },
    {
        "version": "1.24.0",
        "date": "2026-10-12",
        "changes": [
            "Faster and steadier server: if Redis is slow or down, pages no longer hang, and Notes read straight from the database instead.",
            "Redis now has a 64 MB memory limit, writes to disk once instead of twice, and makes room by dropping the oldest expiring data first.",
            "Docker checks the app's health every 30 seconds (database and Redis) and restarts anything that stops answering.",
            "Container logs are capped at 30 MB each, so they can't fill the disk.",
        ],
    },
    {
        "version": "1.23.0",
        "date": "2026-10-12",
        "changes": [
            "Notes can hold links: web addresses (https://… or www.…) are underlined as you type.",
            "Put the cursor on a link and an Open button appears; on a computer, ⌘-click or Ctrl-click opens it right away.",
            "New Insert link button (⌘K): select some text first to turn it into a named link, written as [text](address).",
            "Notes are still saved as plain text, so nothing changes for existing notes.",
        ],
    },
    {
        "version": "1.22.0",
        "date": "2026-10-12",
        "changes": [
            "Code in chat replies can be downloaded as a zip: each code block becomes a file, named the way the AI labels it (for example app.py).",
            "The Chat page shows a Download code button under replies that contain code, and each code block shows its file name.",
            "In Telegram, replies with code also come with the zip file, ready to save.",
            "The AI is asked to label every code file with its name, so the zip keeps folders like templates/index.html.",
        ],
    },
    {
        "version": "1.21.0",
        "date": "2026-10-12",
        "changes": [
            "Settings now shows whether the Telegram bot is connected, and as which bot.",
            "If another program is using the same bot token (for example the Claude Code Telegram plugin), Settings says so and explains how to fix it.",
            "Telegram chats use the AI chosen on the Settings page, including Local AI.",
        ],
    },
    {
        "version": "1.20.0",
        "date": "2026-10-12",
        "changes": [
            "Fixed Chat and the Telegram bot with Local AI: the ai.esm-solution.com firewall (Cloudflare) was blocking the app's requests, which showed up as a rejected API key.",
            "If a firewall blocks the app again, the chat now says so instead of blaming the API key.",
        ],
    },
    {
        "version": "1.19.0",
        "date": "2026-10-12",
        "changes": [
            "Local AI at https://ai.esm-solution.com/api/v1 is now the default AI provider for Chat and the Telegram bot.",
            "Settings has a Models list for the Local AI server: add one model ID per line to make it available.",
            "Pick the model to use from that list; it starts with qwen3/qwen3.6-35b and qwen3/qwen3.8-27b.",
        ],
    },
    {
        "version": "1.18.0",
        "date": "2026-10-12",
        "changes": [
            "Chat and the Telegram bot can now use a local AI instead of Claude: pick the AI provider on the Settings page.",
            "Local AI works with any OpenAI-compatible server (Open WebUI, vLLM, LM Studio, Ollama). It starts set to https://ai.esm-solution.com/api/v1 with the qwen3/qwen3.6-35b model.",
            "Set the server address, API key, and model on the Settings page; changes apply right away.",
            "Replies stream in as they are written, and the model's hidden thinking (<think>) is left out of the reply.",
        ],
    },
    {
        "version": "1.17.0",
        "date": "2026-10-09",
        "changes": [
            "PDF to Word now keeps Thai text at the right size and in bold in Word (Thai uses Word's complex-script settings, which were missing).",
            "Thai fonts get the names Word knows, such as TH Sarabun New, and Thai lines no longer clip their tone marks.",
            "Scanned PDFs are read with Thai + English text recognition (OCR) and rebuilt as editable paragraphs, headings, and table rows.",
            "English inside Thai sentences is read correctly, and broken Thai from older PDFs (split sara am, shifted tone marks) is repaired.",
            "Choose whether scanned pages are recognized automatically, always, or never; the result says what was done.",
            "Word to PDF lays out documents that use TH Sarabun, Angsana, Cordia, or Tahoma with matching Thai fonts.",
        ],
    },
    {
        "version": "1.16.0",
        "date": "2026-10-09",
        "changes": [
            "Added Edit PDF, an Acrobat-style editor opened from the Convert page.",
            "Click any line of text in a PDF to change it; add text, pictures, and a drawn signature; draw, add shapes, highlight, and comment.",
            "Whiteout covers content, and Redact permanently removes text, pictures, and drawings under the box.",
            "Rotate, reorder, duplicate, delete, and insert blank pages; add a watermark and page numbers.",
            "Undo and redo, zoom, drag-and-drop pictures onto a page, and automatic saving so a reload keeps your edits for 12 hours.",
            "Download the edited PDF or save a copy straight into Files. Works on phones and tablets too.",
        ],
    },
    {
        "version": "1.15.0",
        "date": "2026-10-09",
        "changes": [
            "Added Merge PDFs to the Convert page: combine up to 50 PDFs into one, with a bookmark for each file.",
            "Drag the chosen files into a different order, or use the arrow buttons on phones and tablets; remove files one by one.",
            "Dropping or choosing more files now adds them to the list instead of replacing it.",
            "Dropping a file outside a drop area no longer opens it in the browser and leaves the app.",
        ],
    },
    {
        "version": "1.14.1",
        "date": "2026-10-09",
        "changes": [
            "Moved the note Save button to the top toolbar, between the full screen and delete buttons.",
            "The button is always in reach, even in long notes and with the phone keyboard open.",
        ],
    },
    {
        "version": "1.14.0",
        "date": "2026-10-09",
        "changes": [
            "The app can now be opened at http://netappz.local from phones, tablets, and computers on the same network.",
            "The app also listens on port 80, so the address no longer needs :5000. The old address still works.",
            "The netappz.local name follows the server's IP address if it changes.",
        ],
    },
    {
        "version": "1.13.0",
        "date": "2026-10-08",
        "changes": [
            "Added a Settings page for the Anthropic API key, chat model, effort, extra instructions, and the Telegram bot.",
            "Saved settings apply right away, without editing .env or restarting; secrets are never shown in full.",
            "Fixed the Telegram bot stopping as soon as it started checking for messages.",
        ],
    },
    {
        "version": "1.12.0",
        "date": "2026-10-08",
        "changes": [
            "Added a Chat page for talking with Claude, with replies that appear as they are written.",
            "Added an optional Telegram bot that shares the same conversations, so you can chat from anywhere.",
            "Only Telegram accounts you allow can use the bot; /new starts a fresh conversation.",
        ],
    },
    {
        "version": "1.11.0",
        "date": "2026-10-08",
        "changes": [
            "Added a Convert page with Word to PDF, PDF to Word, Image to PDF, and PDF to Image tools.",
            "Image to PDF combines several images into one PDF and supports iPhone HEIC photos.",
            "PDF to Image saves PNG or JPG pages, as a ZIP when the PDF has more than one page.",
        ],
    },
    {
        "version": "1.10.0",
        "date": "2026-10-08",
        "changes": [
            "Notes now fill the whole screen on phones, tablets, laptops, and large displays.",
            "Added a sidebar button to hide the note list and a full-screen button where the browser supports it.",
            "Notes follow the device's light or dark appearance and stay clear of notches and home bars.",
            "Larger tap targets on touch screens and a compact layout for phones in landscape.",
        ],
    },
    {
        "version": "1.9.0",
        "date": "2026-10-08",
        "changes": [
            "Redesigned Notes to look like macOS Notes, with a note list beside a full-height editor.",
            "Notes save automatically while you type; Command-S or Ctrl-S also saves.",
            "Added note search, a compose button for new notes, and a phone layout with a back button.",
        ],
    },
    {
        "version": "1.8.0",
        "date": "2026-10-08",
        "changes": [
            "Added a search box to the update log to filter by version, date, or keyword.",
        ],
    },
    {
        "version": "1.7.0",
        "date": "2026-10-08",
        "changes": [
            "Notes are now stored in PostgreSQL when DATABASE_URL is set; SQLite is still used otherwise.",
            "Sessions are kept in Redis when REDIS_URL is set, so they survive app restarts.",
            "The notes list is cached in Redis and refreshed whenever a note changes.",
            "Docker Compose now starts PostgreSQL and Redis alongside the app.",
        ],
    },
    {
        "version": "1.6.0",
        "date": "2026-10-08",
        "changes": [
            "Added Docker support with a Dockerfile and Docker Compose setup.",
            "The app now runs on the gunicorn production server inside Docker.",
            "Shared files and notes are kept in mounted folders between container restarts.",
        ],
    },
    {
        "version": "1.5.0",
        "date": "2026-10-07",
        "changes": [
            "Added a basic notes page with saved, editable notes.",
        ],
    },
    {
        "version": "1.4.0",
        "date": "2026-10-07",
        "changes": [
            "Added a notes page with persistent create, edit, and delete actions.",
        ],
    },
    {
        "version": "1.3.0",
        "date": "2026-10-07",
        "changes": [
            "Improved the layout and touch controls for phones, tablets, and desktop screens.",
        ],
    },
    {
        "version": "1.2.0",
        "date": "2026-10-07",
        "changes": [
            "Added rename actions for files and folders.",
            "Added confirmed deletion for files and folders.",
        ],
    },
    {
        "version": "1.1.0",
        "date": "2026-10-07",
        "changes": [
            "Removed sign-in so devices on the network can open the file manager directly.",
        ],
    },
    {
        "version": "1.0.0",
        "date": "2026-10-07",
        "changes": [
            "Added LAN file browsing, folder creation, and file or folder uploads.",
            "Added file downloads and ZIP downloads for folders.",
        ],
    },
]
APP_VERSION = UPDATE_LOG[0]["version"]
# Database dumps made by the backup service (scripts/db-backup.sh).
BACKUP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.dump")
SYSTEM_STATUSES = {"ok": "OK", "warning": "Warning", "problem": "Problem"}
SYSTEM_CHECK_STATE = "_system_checks"  # app_settings row: the last automatic check
# Settings → System dashboard: Docker, disks, speed and power, read from /proc and /sys.
HOST_ROOT = Path("/")  # tests point this at a folder with made-up /proc and /sys files
SPEED_TEST_STATE = "_speed_test"  # app_settings row: the last speed test
SPEED_TEST_MB = 16  # written to and read back from the shared files disk
SPEED_SAMPLE_MB = 8  # downloaded by the browser to measure the network to the server


def host_text(*parts):
    """A small /proc or /sys file, stripped, or None when it can't be read."""
    try:
        return HOST_ROOT.joinpath(*parts).read_text(errors="replace").strip()
    except (OSError, ValueError):
        return None


def host_number(*parts):
    try:
        return int(host_text(*parts))
    except (TypeError, ValueError):
        return None


def docker_info():
    """Whether the app runs in Docker, and the container's memory and CPU limits (cgroup v2 or v1)."""
    cgroup = host_text("proc", "1", "cgroup") or ""
    info = {"in_docker": HOST_ROOT.joinpath(".dockerenv").exists() or "docker" in cgroup,
            "container": os.uname().nodename if hasattr(os, "uname") else "", "cpus": os.cpu_count() or 1,
            "memory_used": host_number("sys", "fs", "cgroup", "memory.current"),
            "memory_limit": host_number("sys", "fs", "cgroup", "memory.max"), "cpu_limit": None}
    if info["memory_used"] is None:
        info["memory_used"] = host_number("sys", "fs", "cgroup", "memory", "memory.usage_in_bytes")
        info["memory_limit"] = host_number("sys", "fs", "cgroup", "memory", "memory.limit_in_bytes")
    if info["memory_limit"] and info["memory_limit"] >= 2 ** 60:  # cgroup v1 writes "no limit" as a huge number
        info["memory_limit"] = None
    quota = (host_text("sys", "fs", "cgroup", "cpu.max") or "").split()
    if len(quota) == 2 and quota[0].isdigit() and quota[1].isdigit() and int(quota[1]):
        info["cpu_limit"] = int(quota[0]) / int(quota[1])
    return info


def host_power():
    """CPU load, memory, uptime, temperatures and power supplies (mains, UPS or battery) the server can see."""
    info = {"cpus": os.cpu_count() or 1, "load": None, "memory_total": None, "memory_available": None,
            "uptime": None, "temperatures": [], "supplies": []}
    try:
        info["load"] = os.getloadavg()
    except (AttributeError, OSError):
        pass
    for line in (host_text("proc", "meminfo") or "").splitlines():
        name, _, value = line.partition(":")
        if name in ("MemTotal", "MemAvailable") and value.split() and value.split()[0].isdigit():
            info["memory_total" if name == "MemTotal" else "memory_available"] = int(value.split()[0]) * 1024
    try:
        info["uptime"] = float((host_text("proc", "uptime") or "").split()[0])
    except (IndexError, ValueError):
        pass
    for zone in sorted(HOST_ROOT.joinpath("sys", "class", "thermal").glob("thermal_zone*")):
        millidegrees = host_number(zone, "temp")
        if millidegrees is not None and millidegrees > 0:
            info["temperatures"].append({"name": host_text(zone, "type") or zone.name, "celsius": millidegrees / 1000})
    for supply in sorted(HOST_ROOT.joinpath("sys", "class", "power_supply").glob("*")):
        info["supplies"].append({"name": supply.name, "type": host_text(supply, "type") or "Unknown",
                                 "online": host_number(supply, "online"), "capacity": host_number(supply, "capacity"),
                                 "status": host_text(supply, "status")})
    return info


def duration_text(seconds):
    minutes = int(seconds // 60)
    days, hours = minutes // 1440, minutes // 60 % 24
    if days:
        return f"{days} day{'s' if days != 1 else ''}, {hours} hour{'s' if hours != 1 else ''}"
    if minutes >= 60:
        return f"{minutes // 60} hour{'s' if minutes // 60 != 1 else ''}, {minutes % 60} min"
    return f"{minutes} min"
# Settings → Activity log: what people do in Notes and Chat.
ACTIVITY_AREAS = {"notes": "Notes", "chat": "Chat", "feed": "Feed", "convert": "Convert", "files": "Files",
                  "games": "Games", "support": "IT support", "mediaz": "Mediaz"}
ACTIVITY_DETAIL = 300  # characters of a note title or chat message kept in the log
ACTIVITY_KEEP_DAYS = 365
# Settings → Chat AI: replies that failed, with the technical cause, for administrators.
CHAT_ERROR_KEEP_DAYS = 90
CHAT_ERRORS_SHOWN = 50
CHAT_ERROR_SOURCES = {"web": "Chat page", "telegram": "Telegram", "test": "Connection test"}
# Convert page: each person's conversion log. Administrators see and can delete everyone's.
CONVERT_TOOL_NAMES = {"word2pdf": "Word to PDF", "pdf2word": "PDF to Word", "image2pdf": "Image to PDF",
                      "pdf2image": "PDF to Image", "pdfmerge": "Merge PDFs", "tts": "Text to speech"}
CONVERT_LOG_SHOWN = 50
# Files: who can see a file someone uploaded.
FILE_VISIBILITIES = {"public": "Public", "private": "Private"}
# The Files page (1.67.0) works like Google Drive: each file gets a kind from its extension, which
# picks its icon and lets people filter by type. Kinds are listed in the order the filter shows them.
FILE_KINDS = {
    "folder": ("Folders", "📁", ()),
    "document": ("Documents", "📝", (".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".pages")),
    "sheet": ("Spreadsheets", "📊", (".xls", ".xlsx", ".ods", ".csv", ".tsv", ".numbers")),
    "slides": ("Presentations", "📽️", (".ppt", ".pptx", ".odp", ".key")),
    "pdf": ("PDFs", "📕", (".pdf",)),
    "image": ("Images", "🖼️", (".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".svg", ".tif", ".tiff")),
    "video": ("Videos", "🎬", (".mp4", ".m4v", ".mov", ".webm", ".avi", ".mkv", ".wmv", ".ogv", ".3gp", ".mpg",
                               ".mpeg", ".ts", ".flv")),
    "audio": ("Audio", "🎵", (".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".oga", ".opus", ".weba", ".wma",
                              ".aif", ".aiff", ".mid", ".midi", ".amr")),
    "archive": ("Archives", "🗜️", (".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz")),
    "code": ("Code", "💻", (".py", ".js", ".ts", ".html", ".css", ".json", ".xml", ".yml", ".yaml", ".sh", ".sql",
                            ".java", ".c", ".cpp", ".h", ".go", ".rs", ".php", ".rb")),
    "other": ("Other files", "📄", ()),
}
FILE_KIND_BY_EXTENSION = {ext: kind for kind, (_, _, exts) in FILE_KINDS.items() for ext in exts}
FILE_SORTS = {"name": "Name", "modified": "Last modified", "size": "File size"}
FILE_VIEWS = ("list", "grid")
FILE_SEARCH_LIMIT = 200
# Pictures in Files show a small preview (1.76.0). Previews are JPEGs made once and kept until the picture changes;
# small is for the list and grid, large for the Details panel. Bigger pictures than this just keep their icon.
FILE_THUMB_SIZES = {"small": 240, "large": 800}
FILE_THUMB_MAX_BYTES = 60 * 1024 * 1024
# Mediaz (1.74.0): a Winamp-style player for the audio and video files in Files. It lists at most this many,
# and sends each with a media type the browser understands, since Python doesn't know some of them.
MEDIAZ_LIMIT = 1000
MEDIAZ_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac",
                ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg", ".weba": "audio/webm",
                ".wav": "audio/wav", ".wma": "audio/x-ms-wma", ".aif": "audio/aiff", ".aiff": "audio/aiff",
                ".mid": "audio/midi", ".midi": "audio/midi", ".amr": "audio/amr",
                ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
                ".ogv": "video/ogg", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo", ".wmv": "video/x-ms-wmv",
                ".3gp": "video/3gpp", ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".ts": "video/mp2t",
                ".flv": "video/x-flv"}


def file_kind(path):
    if path.is_dir():
        return "folder"
    return FILE_KIND_BY_EXTENSION.get(path.suffix.lower(), "other")


def file_has_thumb(path):
    """Pictures the server can shrink into a preview. SVG keeps its icon: it may hold scripts."""
    return file_kind(path) == "image" and path.suffix.lower() != ".svg"
REQUEST_KINDS = {"feature": "New feature or change", "problem": "Something isn't working"}
# "queued" hands a request to Claude Code: scripts/claude-worker.sh picks it up (administrators only).
MISSION_STATUSES = {"pending": "Waiting for approval", "approved": "Approved", "returned": "Sent back"}
MISSION_TEXT_LIMIT = 4000
# Daily quests: do something in the app N times today to earn points. Each action is counted from the
# activity log as (area, action prefix); "sent a message" also counts messages from Telegram.
QUEST_ACTIONS = {
    "feed_post": ("feed", "posted", "Post on the Feed"),
    "feed_comment": ("feed", "commented", "Comment on a Feed post"),
    "convert": ("convert", "converted a file", "Convert a file"),
    "upload": ("files", "uploaded", "Upload files to Network Files"),
    "note": ("notes", "created", "Write a note"),
    "chat": ("chat", "sent a message", "Send a message in Chat"),
    "game": ("games", "finished a game", "Finish a game of Thai checkers"),
}
QUEST_STATUSES = {"pending": "Waiting for approval", "approved": "Approved", "declined": "Declined"}
# Quest days run midnight to midnight in this time zone (hours from UTC); Thailand by default.
QUEST_UTC_OFFSET = int(os.environ.get("QUEST_UTC_OFFSET", "7"))
# Missions people propose wait for an administrator; administrators' own missions start approved.
MISSION_APPROVALS = {"proposed": "Waiting for approval", "approved": "Approved", "declined": "Declined"}
# Wallet: points people hold. Administrators deposit them, people transfer them, approved missions pay them.
WALLET_KINDS = {"deposit": "Deposit", "withdraw": "Taken away", "transfer_in": "Received",
                "transfer_out": "Sent", "reward": "Mission reward", "exchange": "Exchanged",
                "bet": "Game bet", "bet_win": "Game winnings", "bet_refund": "Bet returned"}
WALLET_MAX = 1_000_000  # the most points in one deposit, transfer or mission reward
# Supply and demand: deposits and rewards create points; taking back and exchanging use them up.
WALLET_CREATED = ("deposit", "reward")
WALLET_USED = ("withdraw", "exchange")
WALLET_TREND_DAYS = 14
WALLET_PERIOD_DAYS = 30
WALLET_NOTE = 200
# Games (Thai checkers): how often the board page asks for the other player's move, in milliseconds.
GAME_POLL_MS = 1500
GAME_STATUSES = {"waiting": "Waiting for a player", "playing": "Playing", "finished": "Finished",
                 "cancelled": "Cancelled"}
# Game clocks (1.66.0): a room closes if nobody joins in time, and a player who runs out of time for a move loses.
GAME_ROOM_MINUTES = {5: "5 minutes", 10: "10 minutes", 30: "30 minutes", 60: "1 hour"}
GAME_ROOM_DEFAULT = 10
GAME_MOVE_SECONDS = {30: "30 seconds", 60: "1 minute", 120: "2 minutes", 300: "5 minutes", 0: "No limit"}
GAME_MOVE_DEFAULT = 60
WALLET_SHOWN = 100
# Announcements float at the top of every page; the level picks the color.
ANNOUNCEMENT_LEVELS = {"info": "Information", "success": "Good news", "warning": "Important", "urgent": "Urgent"}
ANNOUNCEMENT_LIMIT = 300
ANNOUNCEMENTS_SHOWN = 3
# IT support jobs (1.62.0): anyone reports a problem, someone on IT support takes the job and finishes it.
SUPPORT_STATUSES = {"open": "Waiting", "in_progress": "In progress", "done": "Done"}
SUPPORT_CATEGORIES = {"computer": "💻 Computer", "network": "🌐 Network & Wi-Fi", "printer": "🖨️ Printer",
                      "account": "🔑 Account & password", "software": "🧩 Software", "phone": "📱 Phone",
                      "other": "🛠️ Something else"}
SUPPORT_PRIORITIES = {"low": "Low", "normal": "Normal", "high": "High", "urgent": "Urgent"}
# What each urgency means, shown on the request form so everyone picks the same way (1.69.0).
SUPPORT_PRIORITY_HINTS = {"low": "It can wait, nothing is stopped", "normal": "Please fix it within a day",
                          "high": "My work is slowed down", "urgent": "My work has stopped"}
SUPPORT_VIEWS = {"active": "To do", "mine": "My requests", "taken": "My jobs", "done": "Done", "all": "All"}
SUPPORT_TEXT_LIMIT = 4000
SUPPORT_SHEET_NAME = "IT support jobs"
# Request #47: the Google Sheet fills Status and How urgent with the usual helpdesk colors (Google's light shades).
SUPPORT_SHEET_STATUS_COLORS = {"open": "#FFF2CC", "in_progress": "#CFE2F3", "done": "#D9EAD3"}
SUPPORT_SHEET_PRIORITY_COLORS = {"low": "#EFEFEF", "high": "#FCE5CD", "urgent": "#F4CCCC"}


def support_ticket(job_id):
    """The job's ticket number, like IT-00042, the way helpdesks number their jobs."""
    return f"IT-{int(job_id):05d}"
REQUEST_STATUSES = {"open": "Waiting", "queued": "Sent to Claude", "in_progress": "In progress", "done": "Done"}
# How many requests and patch notes the Update log shows on a page. 0 means all of them.
PAGE_SIZES = (5, 10, 20, 50, 0)
PAGE_SIZE_DEFAULT = 10


def paginate(items, page, per_page):
    """One page of items, with what the page links need. per_page 0 shows everything on one page."""
    total = len(items)
    pages = max(1, -(-total // per_page)) if per_page else 1
    try:
        page = min(max(int(page), 1), pages)
    except (TypeError, ValueError):
        page = 1
    start = (page - 1) * per_page if per_page else 0
    end = min(start + per_page, total) if per_page else total
    return {"items": items[start:end], "page": page, "pages": pages, "per_page": per_page,
            "total": total, "first": start + 1 if total else 0, "last": end}


def chosen_page_size(arg, session_key):
    """The page size asked for in the link, else the one this person chose last time."""
    asked = request.args.get(arg, "")
    if asked.isdigit() and int(asked) in PAGE_SIZES:
        session[session_key] = int(asked)
    size = session.get(session_key, PAGE_SIZE_DEFAULT)
    return size if size in PAGE_SIZES else PAGE_SIZE_DEFAULT
# Photos and videos on the Feed. HEIC photos from iPhones are turned into JPEG.
FEED_IMAGES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
               ".webp": "image/webp", ".heic": "image/jpeg", ".heif": "image/jpeg"}
# QuickTime (.mov) from phones is H.264 in an MP4-style box, which browsers play as video/mp4.
FEED_VIDEOS = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".webm": "video/webm"}
FEED_MAX_FILES = 10
FEED_MAX_IMAGE = 25 * 1024 * 1024
FEED_MAX_VIDEO = 500 * 1024 * 1024
FEED_POST_LIMIT = 5000
FEED_COMMENT_LIMIT = 2000
MENTION = re.compile(r"(?<![\w@.])@([A-Za-z0-9._-]{1,39}[A-Za-z0-9_-])")
# Links and @mentions in one pass, so a mention inside a link is left alone.
FEED_TOKENS = re.compile(r"(?P<link>https?://[^\s<]+[^\s<.,;:!?)\]'\"])|(?<![\w@.])@(?P<name>[A-Za-z0-9._-]{1,39}[A-Za-z0-9_-])")
SIGNUP_MODES = {
    "approval": "Anyone can sign up; an administrator approves each new account",
    "open": "Anyone can sign up and start right away",
    "off": "Off: only administrators add people",
}


def verify_telegram_token(token):
    """Return the bot's @username, or raise ValueError when Telegram rejects the token."""
    from telegram_bot import Telegram

    try:
        return Telegram(token).call("getMe", http_timeout=10).get("username", "")
    except Exception as error:
        raise ValueError(f"Telegram did not accept this bot token ({error}).") from error


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("FILES_SECRET_KEY") or secrets.token_hex(32),
        FILES_ROOT=os.environ.get("FILES_ROOT", str(Path(__file__).parent / "shared")),
        NOTES_DATABASE=os.environ.get(
            "NOTES_DATABASE", str(Path(app.instance_path) / "notes.sqlite3")
        ),
        DATABASE_URL=os.environ.get("DATABASE_URL"),
        REDIS_URL=os.environ.get("REDIS_URL"),
        MAX_CONTENT_LENGTH=5 * 1024 * 1024 * 1024,
    )
    if test_config:
        app.config.update(test_config)

    root = Path(app.config["FILES_ROOT"]).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    app.config["FILES_ROOT"] = root
    # Photos and videos posted on the Feed, kept apart from the shared files.
    feed_media_dir = Path(
        app.config.get("FEED_MEDIA") or os.environ.get("FEED_MEDIA")
        or Path(app.config["NOTES_DATABASE"]).expanduser().parent / "feed"
    ).resolve()
    feed_media_dir.mkdir(parents=True, exist_ok=True)
    database_url = app.config["DATABASE_URL"]
    if database_url:
        import psycopg
        from psycopg.rows import dict_row

        @contextmanager
        def notes_connection():
            with psycopg.connect(database_url, row_factory=dict_row) as connection:
                yield connection

        def sql(query):
            return query.replace("?", "%s")

        returning_id = " RETURNING id"
        id_column = "id SERIAL PRIMARY KEY"
        timestamp_type = "TIMESTAMP"
        timestamp_select = "to_char({0}, 'YYYY-MM-DD HH24:MI:SS') AS {0}"
    else:
        notes_database = Path(app.config["NOTES_DATABASE"]).expanduser().resolve()
        notes_database.parent.mkdir(parents=True, exist_ok=True)

        @contextmanager
        def notes_connection():
            connection = sqlite3.connect(notes_database)
            connection.row_factory = sqlite3.Row
            try:
                with connection:
                    yield connection
            finally:
                connection.close()

        def sql(query):
            return query

        returning_id = ""
        id_column = "id INTEGER PRIMARY KEY AUTOINCREMENT"
        timestamp_type = "TEXT"
        timestamp_select = "{0}"

    def lock_schema(connection):
        """The web app and the Telegram bot start together; on Postgres only one may change tables at a time."""
        if database_url:
            connection.execute("SELECT pg_advisory_xact_lock(4207301)")

    def table_columns(connection, table):
        if database_url:
            rows = connection.execute(
                "SELECT column_name AS name FROM information_schema.columns WHERE table_name = %s", (table,)
            ).fetchall()
        else:
            rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
        return {row["name"] for row in rows}

    def time_as(column, alias="created_at"):
        """A timestamp column read as "YYYY-MM-DD HH:MM:SS" under a plain name, on either database."""
        if database_url:
            return f"to_char({column}, 'YYYY-MM-DD HH24:MI:SS') AS {alias}"
        return f"{column} AS {alias}"

    def placeholders(values):
        return ", ".join("?" for _ in values)

    with notes_connection() as connection:
        lock_schema(connection)
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS notes (
                {id_column},
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Private notes (1.34.0): each note belongs to the person who wrote it.
        if "user_id" not in table_columns(connection, "notes"):
            connection.execute("ALTER TABLE notes ADD COLUMN user_id INTEGER")
        connection.execute("CREATE INDEX IF NOT EXISTS notes_user ON notes (user_id)")
        # Pinned notes (1.49.0) stay at the top of the list.
        if "pinned" not in table_columns(connection, "notes"):
            connection.execute("ALTER TABLE notes ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")

    notes_query = (
        "SELECT id, title, content, pinned, "
        f"{timestamp_select.format('created_at')}, {timestamp_select.format('updated_at')} "
        "FROM notes WHERE user_id = ? ORDER BY pinned DESC, notes.updated_at DESC, id DESC"
    )

    # Redis keeps sessions server-side and caches the notes list when configured.
    cache = None
    if app.config["REDIS_URL"]:
        import redis

        # Short timeouts so a stuck Redis fails fast instead of hanging every request.
        cache = redis.Redis.from_url(
            app.config["REDIS_URL"],
            socket_connect_timeout=3,
            socket_timeout=3,
            socket_keepalive=True,
            health_check_interval=30,
            retry_on_timeout=True,
        )
        app.config.update(SESSION_TYPE="redis", SESSION_REDIS=cache, SESSION_KEY_PREFIX="session:")
        Session(app)
    cache_errors = (redis.RedisError,) if cache is not None else ()

    def notes_cache_key(user_id):
        return f"notes:list:{user_id}"

    def load_notes(user_id):
        """One person's notes, newest first."""
        # The notes cache is optional: on any Redis error, read the database directly.
        if cache is not None:
            try:
                cached = cache.get(notes_cache_key(user_id))
                if cached is not None:
                    return json.loads(cached)
            except cache_errors as error:
                app.logger.warning("Notes cache unavailable: %s", error)
        with notes_connection() as connection:
            rows = [dict(row) for row in connection.execute(sql(notes_query), (user_id,)).fetchall()]
        if cache is not None:
            try:
                cache.set(notes_cache_key(user_id), json.dumps(rows), ex=300)
            except cache_errors:
                pass
        return rows

    def invalidate_notes(user_id):
        if cache is not None:
            try:
                cache.delete(notes_cache_key(user_id))
            except cache_errors as error:
                app.logger.warning("Could not clear the notes cache: %s", error)

    with notes_connection() as connection:
        lock_schema(connection)
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS chat_conversations (
                {id_column},
                title TEXT NOT NULL,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS chat_messages (
                {id_column},
                conversation_id INTEGER NOT NULL REFERENCES chat_conversations (id),
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                source TEXT NOT NULL,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Private chats (1.34.0): each conversation belongs to one person.
        if "user_id" not in table_columns(connection, "chat_conversations"):
            connection.execute("ALTER TABLE chat_conversations ADD COLUMN user_id INTEGER")
        connection.execute("CREATE INDEX IF NOT EXISTS chat_conversations_user ON chat_conversations (user_id)")
        # What people do in Notes and Chat, for administrators (Settings → Activity log).
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS activity_log (
                {id_column},
                user_id INTEGER,
                username TEXT NOT NULL DEFAULT '',
                area TEXT NOT NULL,
                action TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute("CREATE INDEX IF NOT EXISTS activity_log_created ON activity_log (created_at)")
        # Conversions on the Convert page (1.35.0): file names and results only, never the files.
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS convert_log (
                {id_column},
                user_id INTEGER,
                username TEXT NOT NULL DEFAULT '',
                tool TEXT NOT NULL,
                files TEXT NOT NULL DEFAULT '',
                result TEXT NOT NULL DEFAULT '',
                ok INTEGER NOT NULL DEFAULT 1,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute("CREATE INDEX IF NOT EXISTS convert_log_user ON convert_log (user_id)")
        # Chat AI replies that failed (1.60.0), from the Chat page, Telegram or the connection test.
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS chat_error_log (
                {id_column},
                source TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '',
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

    class ActivityLog:
        """Who did what in Notes and Chat. The username is copied so entries outlive deleted accounts."""

        def add(self, user_id, area, action, detail=""):
            detail = " ".join(detail.split())
            detail = detail if len(detail) <= ACTIVITY_DETAIL else detail[:ACTIVITY_DETAIL - 1] + "…"
            with notes_connection() as connection:
                connection.execute(
                    sql(
                        "INSERT INTO activity_log (user_id, username, area, action, detail) "
                        "VALUES (?, COALESCE((SELECT username FROM users WHERE id = ?), ''), ?, ?, ?)"
                    ),
                    (user_id, user_id, area, action, detail),
                )

        def search(self, username="", area="", query="", before_id=None, limit=100):
            conditions, params = [], []
            if username:
                conditions.append("username = ?")
                params.append(username)
            if area:
                conditions.append("area = ?")
                params.append(area)
            if query:
                conditions.append("(LOWER(detail) LIKE ? OR LOWER(action) LIKE ?)")
                params += [f"%{query.lower()}%"] * 2
            if before_id:
                conditions.append("id < ?")
                params.append(before_id)
            where = f"WHERE {' AND '.join(conditions)} " if conditions else ""
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(
                        f"SELECT id, username, area, action, detail, {timestamp_select.format('created_at')} "
                        f"FROM activity_log {where}ORDER BY id DESC LIMIT ?"
                    ),
                    (*params, limit),
                ).fetchall()
            return [dict(row) for row in rows]

        def usernames(self):
            with notes_connection() as connection:
                rows = connection.execute(
                    "SELECT DISTINCT username FROM activity_log WHERE username <> '' ORDER BY username"
                ).fetchall()
            return [row["username"] for row in rows]

        def count(self, user_id, area, action, since):
            """How many times this person did this (area, action prefix) since a UTC time."""
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT COUNT(*) AS n FROM activity_log WHERE user_id = ? AND area = ? "
                        "AND action LIKE ? AND created_at >= ?"),
                    (user_id, area, f"{action}%", since),
                ).fetchone()
            return row["n"]

        def count_since(self, hours):
            since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT COUNT(*) AS n FROM activity_log WHERE created_at >= ?"), (since,)
                ).fetchone()
            return row["n"]

        def prune(self, days=ACTIVITY_KEEP_DAYS):
            before = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM activity_log WHERE created_at < ?"), (before,))

    activity_log = ActivityLog()
    app.extensions["activity"] = activity_log

    class ConvertLog:
        """Who converted what on the Convert page, and how it went. The files themselves are never kept."""

        def add(self, user_id, tool, files, result, ok=True):
            files = ", ".join(files)
            files = files if len(files) <= ACTIVITY_DETAIL else files[:ACTIVITY_DETAIL - 1] + "…"
            result = " ".join(result.split())[:ACTIVITY_DETAIL]
            with notes_connection() as connection:
                connection.execute(
                    sql(
                        "INSERT INTO convert_log (user_id, username, tool, files, result, ok) "
                        "VALUES (?, COALESCE((SELECT username FROM users WHERE id = ?), ''), ?, ?, ?, ?)"
                    ),
                    (user_id, user_id, tool, files, result, 1 if ok else 0),
                )

        def entries(self, user_id=None, limit=CONVERT_LOG_SHOWN):
            """Newest first: one person's entries, or everyone's when user_id is None."""
            where, params = ("WHERE user_id = ? ", (user_id,)) if user_id is not None else ("", ())
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(
                        f"SELECT id, user_id, username, tool, files, result, ok, "
                        f"{timestamp_select.format('created_at')} FROM convert_log {where}ORDER BY id DESC LIMIT ?"
                    ),
                    (*params, limit),
                ).fetchall()
            return [dict(row) for row in rows]

        def owner(self, entry_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT user_id FROM convert_log WHERE id = ?"), (entry_id,)
                ).fetchone()
            return None if row is None else row["user_id"]

        def delete(self, entry_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM convert_log WHERE id = ?"), (entry_id,))

        def clear(self, user_id=None):
            with notes_connection() as connection:
                if user_id is None:
                    connection.execute("DELETE FROM convert_log")
                else:
                    connection.execute(sql("DELETE FROM convert_log WHERE user_id = ?"), (user_id,))

        def prune(self, days=ACTIVITY_KEEP_DAYS):
            before = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM convert_log WHERE created_at < ?"), (before,))

    convert_log = ConvertLog()
    app.extensions["convert_log"] = convert_log

    class ChatErrorLog:
        """Chat AI replies that failed, so administrators can see what went wrong and when."""

        def add(self, source, provider, model, message, detail=""):
            with notes_connection() as connection:
                connection.execute(
                    sql("INSERT INTO chat_error_log (source, provider, model, message, detail) VALUES (?, ?, ?, ?, ?)"),
                    (source[:20], provider[:20], model[:200], message[:1000], detail[:2000]),
                )

        def entries(self, limit=CHAT_ERRORS_SHOWN):
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(
                        f"SELECT id, source, provider, model, message, detail, "
                        f"{timestamp_select.format('created_at')} FROM chat_error_log ORDER BY id DESC LIMIT ?"
                    ),
                    (limit,),
                ).fetchall()
            return [dict(row) for row in rows]

        def count_since(self, hours):
            since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT COUNT(*) AS n FROM chat_error_log WHERE created_at >= ?"), (since,)
                ).fetchone()
            return row["n"]

        def clear(self):
            with notes_connection() as connection:
                connection.execute("DELETE FROM chat_error_log")

        def prune(self, days=CHAT_ERROR_KEEP_DAYS):
            before = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM chat_error_log WHERE created_at < ?"), (before,))

    chat_error_log = ChatErrorLog()
    app.extensions["chat_errors"] = chat_error_log

    class ChatStore:
        """Each person's conversations, from the web chat page and (for the bot's owner) Telegram."""

        conversation_columns = (
            f"id, title, {timestamp_select.format('created_at')}, {timestamp_select.format('updated_at')}"
        )

        def conversations(self, user_id):
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(
                        f"SELECT {self.conversation_columns} FROM chat_conversations WHERE user_id = ? "
                        "ORDER BY chat_conversations.updated_at DESC, id DESC"
                    ),
                    (user_id,),
                ).fetchall()
            return [dict(row) for row in rows]

        def conversation(self, conversation_id, user_id):
            """The conversation if it belongs to this person, else None."""
            with notes_connection() as connection:
                row = connection.execute(
                    sql(f"SELECT {self.conversation_columns} FROM chat_conversations WHERE id = ? AND user_id = ?"),
                    (conversation_id, user_id),
                ).fetchone()
            return dict(row) if row else None

        def latest_id(self, user_id):
            conversations = self.conversations(user_id)
            return conversations[0]["id"] if conversations else None

        def create(self, user_id, title="New chat"):
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("INSERT INTO chat_conversations (title, user_id) VALUES (?, ?)") + returning_id,
                    (title, user_id),
                )
                return cursor.fetchone()["id"] if returning_id else cursor.lastrowid

        def telegram_owner(self):
            """The Telegram bot has no sign-in, so its chats belong to the first administrator."""
            with notes_connection() as connection:
                row = connection.execute(
                    "SELECT MIN(id) AS id FROM users WHERE is_admin = 1 AND is_active = 1"
                ).fetchone()
            return row["id"] if row else None

        def messages(self, conversation_id, after_id=0):
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(
                        "SELECT id, role, content, source, "
                        f"{timestamp_select.format('created_at')} FROM chat_messages "
                        "WHERE conversation_id = ? AND id > ? ORDER BY id"
                    ),
                    (conversation_id, after_id),
                ).fetchall()
            return [dict(row) for row in rows]

        def message(self, message_id, user_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql(
                        "SELECT chat_messages.id, conversation_id, role, content FROM chat_messages "
                        "JOIN chat_conversations ON chat_conversations.id = chat_messages.conversation_id "
                        "WHERE chat_messages.id = ? AND chat_conversations.user_id = ?"
                    ),
                    (message_id, user_id),
                ).fetchone()
            return dict(row) if row else None

        def add(self, conversation_id, role, content, source):
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql(
                        "INSERT INTO chat_messages (conversation_id, role, content, source) "
                        "VALUES (?, ?, ?, ?)"
                    )
                    + returning_id,
                    (conversation_id, role, content, source),
                )
                message_id = cursor.fetchone()["id"] if returning_id else cursor.lastrowid
                connection.execute(
                    sql("UPDATE chat_conversations SET updated_at = CURRENT_TIMESTAMP WHERE id = ?"),
                    (conversation_id,),
                )
                if role == "user":
                    # The first message names the conversation, like most chat apps.
                    connection.execute(
                        sql(
                            "UPDATE chat_conversations SET title = ? "
                            "WHERE id = ? AND title = 'New chat'"
                        ),
                        (" ".join(content.split())[:60] or "New chat", conversation_id),
                    )
            return message_id

        def delete(self, conversation_id, user_id):
            if self.conversation(conversation_id, user_id) is None:
                return False
            with notes_connection() as connection:
                connection.execute(
                    sql("DELETE FROM chat_messages WHERE conversation_id = ?"), (conversation_id,)
                )
                connection.execute(sql("DELETE FROM chat_conversations WHERE id = ?"), (conversation_id,))
            return True

        def delete_user_content(self, user_id):
            with notes_connection() as connection:
                connection.execute(
                    sql(
                        "DELETE FROM chat_messages WHERE conversation_id IN "
                        "(SELECT id FROM chat_conversations WHERE user_id = ?)"
                    ),
                    (user_id,),
                )
                connection.execute(sql("DELETE FROM chat_conversations WHERE user_id = ?"), (user_id,))
                connection.execute(sql("DELETE FROM notes WHERE user_id = ?"), (user_id,))

    chat_store = ChatStore()
    app.extensions["chat"] = chat_store

    with notes_connection() as connection:
        lock_schema(connection)
        connection.execute(
            "CREATE TABLE IF NOT EXISTS app_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS users (
                {id_column},
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS user_requests (
                {id_column},
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                requested_by TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                done_version TEXT NOT NULL DEFAULT '',
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Claude processing (1.32.0): who sent a request to Claude, and Claude's result.
        existing = table_columns(connection, "user_requests")
        for column in ("sent_by", "note"):
            if column not in existing:
                connection.execute(f"ALTER TABLE user_requests ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")

        # Sign-up (1.29.0): accounts made on the sign-up page can wait for an administrator.
        existing = table_columns(connection, "users")
        # Sign-up (1.29.0) and profiles (1.30.0) added these columns to existing databases.
        for column, definition in (("is_active", "INTEGER NOT NULL DEFAULT 1"), ("avatar", "TEXT NOT NULL DEFAULT ''"),
                                   ("bio", "TEXT NOT NULL DEFAULT ''"), ("prefs", "TEXT NOT NULL DEFAULT '{}'")):
            if column not in existing:
                connection.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
        # Notes and chats from before 1.34.0 were shared by everyone; give them to the first administrator.
        owner = connection.execute("SELECT MIN(id) AS id FROM users WHERE is_admin = 1").fetchone()["id"]
        if owner is not None:
            for table in ("notes", "chat_conversations"):
                connection.execute(sql(f"UPDATE {table} SET user_id = ? WHERE user_id IS NULL"), (owner,))
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS feed_posts (
                {id_column},
                user_id INTEGER NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS feed_media (
                {id_column},
                post_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                stored TEXT NOT NULL,
                mime TEXT NOT NULL,
                position INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS feed_comments (
                {id_column},
                post_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                body TEXT NOT NULL,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS feed_likes (
                post_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (post_id, user_id)
            )
            """
        )
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS notifications (
                {id_column},
                user_id INTEGER NOT NULL,
                actor_id INTEGER,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                link TEXT NOT NULL DEFAULT '',
                post_id INTEGER,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Missions (1.36.0): tasks administrators set, the work people hand in, and its approval.
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS missions (
                {id_column},
                title TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                created_by INTEGER,
                is_open INTEGER NOT NULL DEFAULT 1,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS mission_submissions (
                {id_column},
                mission_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                body TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                review_note TEXT NOT NULL DEFAULT '',
                reviewed_by INTEGER,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Rewards (1.37.0): approved mission work pays points into the wallet.
        if "reward" not in table_columns(connection, "missions"):
            connection.execute("ALTER TABLE missions ADD COLUMN reward INTEGER NOT NULL DEFAULT 0")
        # Proposed missions (1.40.0): anyone can propose one; an administrator approves or declines it.
        existing = table_columns(connection, "missions")
        # Mission dates (1.42.0): optional first and last day (YYYY-MM-DD, quest time zone) to submit work.
        for column, definition in (("approval", "TEXT NOT NULL DEFAULT 'approved'"),
                                   ("approval_note", "TEXT NOT NULL DEFAULT ''"),
                                   ("starts_on", "TEXT NOT NULL DEFAULT ''"),
                                   ("ends_on", "TEXT NOT NULL DEFAULT ''"),
                                   # Mission pictures (1.48.0): a cover image that promotes the mission.
                                   ("image", "TEXT NOT NULL DEFAULT ''")):
            if column not in existing:
                connection.execute(f"ALTER TABLE missions ADD COLUMN {column} {definition}")
        # IT support jobs (1.62.0): a problem someone reports, who took the job, and how it was fixed.
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS support_jobs (
                {id_column},
                title TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'other',
                priority TEXT NOT NULL DEFAULT 'normal',
                place TEXT NOT NULL DEFAULT '',
                requested_by INTEGER,
                assigned_to INTEGER,
                status TEXT NOT NULL DEFAULT 'open',
                resolution TEXT NOT NULL DEFAULT '',
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Support pictures (1.65.0): a screenshot or photo of the problem, stored with the mission pictures.
        if "image" not in table_columns(connection, "support_jobs"):
            connection.execute("ALTER TABLE support_jobs ADD COLUMN image TEXT NOT NULL DEFAULT ''")
        # Google Docs (1.70.0): the link to the job sheet's shared Google Doc, once someone makes one.
        if "google_doc" not in table_columns(connection, "support_jobs"):
            connection.execute("ALTER TABLE support_jobs ADD COLUMN google_doc TEXT NOT NULL DEFAULT ''")
        # Wallet (1.37.0): every change to someone's points is a row; the balance is their sum.
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS wallet_entries (
                {id_column},
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                kind TEXT NOT NULL,
                other_id INTEGER,
                note TEXT NOT NULL DEFAULT '',
                created_by INTEGER,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Exchange (1.47.0): things administrators offer for points; stock -1 means no limit.
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS wallet_offers (
                {id_column},
                title TEXT NOT NULL,
                price INTEGER NOT NULL,
                stock INTEGER NOT NULL DEFAULT -1,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_by INTEGER,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Reward goals (1.51.0): rewards can say more about themselves (a trip's dates, where to), and each
        # person can pick one reward as the goal they save their points for.
        if "details" not in table_columns(connection, "wallet_offers"):
            connection.execute("ALTER TABLE wallet_offers ADD COLUMN details TEXT NOT NULL DEFAULT ''")
        # Reward pictures (1.52.0): a cover image on the reward's card, stored with the mission pictures.
        if "image" not in table_columns(connection, "wallet_offers"):
            connection.execute("ALTER TABLE wallet_offers ADD COLUMN image TEXT NOT NULL DEFAULT ''")
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS reward_goals (
                user_id INTEGER PRIMARY KEY,
                offer_id INTEGER NOT NULL,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Announcements (1.38.0): floating messages for everyone, set by administrators.
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS announcements (
                {id_column},
                message TEXT NOT NULL,
                level TEXT NOT NULL DEFAULT 'info',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_by INTEGER,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Daily quests (1.41.0): administrators set them; people claim the reward once a day.
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS quests (
                {id_column},
                title TEXT NOT NULL,
                action TEXT NOT NULL,
                target INTEGER NOT NULL DEFAULT 1,
                reward INTEGER NOT NULL DEFAULT 0,
                needs_approval INTEGER NOT NULL DEFAULT 1,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_by INTEGER,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS quest_claims (
                {id_column},
                quest_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT NOT NULL DEFAULT '',
                reviewed_by INTEGER,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Games (1.57.0): Thai checkers against the computer or another person, with an optional bet.
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS games (
                {id_column},
                mode TEXT NOT NULL,
                level TEXT NOT NULL DEFAULT '',
                white_id INTEGER,
                black_id INTEGER,
                bet INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                winner TEXT NOT NULL DEFAULT '',
                ending TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 0,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Game clocks (1.66.0): how long a room waits for a player, and the time for each move (0 = no limit).
        for column in ("room_minutes", "move_seconds"):
            if column not in table_columns(connection, "games"):
                connection.execute(f"ALTER TABLE games ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        # File owners (1.59.0): who uploaded each file, whether it's private, and how often it was downloaded.
        # Files without a row (from before 1.59.0) are public and belong to no one.
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS file_meta (
                path TEXT PRIMARY KEY,
                user_id INTEGER,
                visibility TEXT NOT NULL DEFAULT 'public',
                downloads INTEGER NOT NULL DEFAULT 0,
                created_at {timestamp_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        for statement in (
            "CREATE INDEX IF NOT EXISTS games_status ON games (status, id)",
            "CREATE UNIQUE INDEX IF NOT EXISTS quest_claims_once ON quest_claims (quest_id, user_id, day)",
            "CREATE INDEX IF NOT EXISTS activity_log_user ON activity_log (user_id, area, created_at)",
            "CREATE INDEX IF NOT EXISTS wallet_entries_user ON wallet_entries (user_id, id)",
            "CREATE INDEX IF NOT EXISTS mission_submissions_mission ON mission_submissions (mission_id, user_id)",
            "CREATE INDEX IF NOT EXISTS notifications_user ON notifications (user_id, is_read, id)",
            "CREATE INDEX IF NOT EXISTS support_jobs_status ON support_jobs (status, id)",
            "CREATE INDEX IF NOT EXISTS feed_comments_post ON feed_comments (post_id, id)",
            "CREATE INDEX IF NOT EXISTS feed_media_post ON feed_media (post_id, position)",
        ):
            connection.execute(statement)

    class SettingsStore:
        """Values saved on the Settings page, shared with the Telegram bot through the database."""

        def all(self):
            with notes_connection() as connection:
                rows = connection.execute("SELECT name, value FROM app_settings").fetchall()
            return {row["name"]: row["value"] for row in rows}

        def get(self, name):
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT value FROM app_settings WHERE name = ?"), (name,)
                ).fetchone()
            return row["value"] if row else None

        def save(self, changes):
            """Apply {name: value}; a value of None removes the saved setting."""
            with notes_connection() as connection:
                for name, value in changes.items():
                    if value is None:
                        connection.execute(sql("DELETE FROM app_settings WHERE name = ?"), (name,))
                    else:
                        connection.execute(
                            sql(
                                "INSERT INTO app_settings (name, value) VALUES (?, ?) "
                                "ON CONFLICT (name) DO UPDATE SET value = excluded.value"
                            ),
                            (name, value),
                        )

    class RequestStore:
        """Requests from the people who use the app (features, problems) and how far along they are."""

        columns = (
            "id, kind, title, details, requested_by, status, done_version, sent_by, note, "
            f"{timestamp_select.format('created_at')}, {timestamp_select.format('updated_at')}"
        )

        def all(self):
            with notes_connection() as connection:
                rows = connection.execute(
                    f"SELECT {self.columns} FROM user_requests ORDER BY "
                    "CASE status WHEN 'in_progress' THEN 0 WHEN 'queued' THEN 1 WHEN 'open' THEN 2 ELSE 3 END, "
                    "updated_at DESC, id DESC"
                ).fetchall()
            return [dict(row) for row in rows]

        def get(self, request_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql(f"SELECT {self.columns} FROM user_requests WHERE id = ?"), (request_id,)
                ).fetchone()
            return dict(row) if row else None

        def add(self, kind, title, details, requested_by):
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("INSERT INTO user_requests (kind, title, details, requested_by) VALUES (?, ?, ?, ?)")
                    + returning_id,
                    (kind, title, details, requested_by),
                )
                return cursor.fetchone()["id"] if returning_id else cursor.lastrowid

        def set_status(self, request_id, status, done_version="", sent_by="", note=""):
            with notes_connection() as connection:
                connection.execute(
                    sql(
                        "UPDATE user_requests SET status = ?, done_version = ?, sent_by = ?, note = ?, "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = ?"
                    ),
                    (status, done_version, sent_by, note, request_id),
                )

        def next_queued(self):
            """The oldest request an administrator sent to Claude, or None."""
            with notes_connection() as connection:
                row = connection.execute(
                    f"SELECT {self.columns} FROM user_requests WHERE status = 'queued' ORDER BY updated_at, id"
                ).fetchone()
            return dict(row) if row else None

        def delete(self, request_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM user_requests WHERE id = ?"), (request_id,))

    class SupportStore:
        """IT support jobs: problems people report, and who on IT support takes and finishes each one."""

        columns = (
            "support_jobs.id, support_jobs.title, support_jobs.details, support_jobs.category, "
            "support_jobs.priority, support_jobs.place, support_jobs.requested_by, support_jobs.assigned_to, "
            "support_jobs.status, support_jobs.resolution, support_jobs.image, support_jobs.google_doc, "
            "requesters.username AS requester, "
            f"helpers.username AS helper, {time_as('support_jobs.created_at')}, "
            f"{time_as('support_jobs.updated_at', 'updated_at')}"
        )
        joins = ("FROM support_jobs LEFT JOIN users requesters ON requesters.id = support_jobs.requested_by "
                 "LEFT JOIN users helpers ON helpers.id = support_jobs.assigned_to")

        def all(self):
            """Every job: waiting and in progress first, the most urgent first, then oldest first."""
            with notes_connection() as connection:
                rows = connection.execute(
                    f"SELECT {self.columns} {self.joins} ORDER BY "
                    "CASE support_jobs.status WHEN 'done' THEN 1 ELSE 0 END, "
                    "CASE support_jobs.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END, "
                    "support_jobs.id"
                ).fetchall()
            jobs = [dict(row) for row in rows]
            # Finished jobs read newest first.
            done = sorted((job for job in jobs if job["status"] == "done"), key=lambda job: job["updated_at"],
                          reverse=True)
            return [job for job in jobs if job["status"] != "done"] + done

        def job(self, job_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql(f"SELECT {self.columns} {self.joins} WHERE support_jobs.id = ?"), (job_id,)
                ).fetchone()
            return dict(row) if row else None

        def add(self, title, details, category, priority, place, requested_by, image=""):
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("INSERT INTO support_jobs (title, details, category, priority, place, requested_by, image) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)") + returning_id,
                    (title, details, category, priority, place, requested_by, image),
                )
                return cursor.fetchone()["id"] if returning_id else cursor.lastrowid

        def update(self, job_id, title, details, category, priority, place, image):
            with notes_connection() as connection:
                connection.execute(
                    sql("UPDATE support_jobs SET title = ?, details = ?, category = ?, priority = ?, place = ?, "
                        "image = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?"),
                    (title, details, category, priority, place, image, job_id),
                )

        def take(self, job_id, user_id):
            """Give a waiting job to this person. False when someone else got it first."""
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("UPDATE support_jobs SET status = 'in_progress', assigned_to = ?, "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'open'"),
                    (user_id, job_id),
                )
                return cursor.rowcount == 1

        def set_status(self, job_id, status, assigned_to, resolution):
            with notes_connection() as connection:
                connection.execute(
                    sql("UPDATE support_jobs SET status = ?, assigned_to = ?, resolution = ?, "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = ?"),
                    (status, assigned_to, resolution, job_id),
                )

        def set_google_doc(self, job_id, link):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE support_jobs SET google_doc = ? WHERE id = ?"), (link, job_id))

        def delete(self, job_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM support_jobs WHERE id = ?"), (job_id,))

        def delete_user_content(self, user_id):
            """When an account is deleted, its jobs stay; jobs it was working on wait for someone else."""
            with notes_connection() as connection:
                connection.execute(sql("UPDATE support_jobs SET requested_by = NULL WHERE requested_by = ?"),
                                   (user_id,))
                connection.execute(sql("UPDATE support_jobs SET status = 'open', assigned_to = NULL "
                                       "WHERE assigned_to = ? AND status = 'in_progress'"), (user_id,))
                connection.execute(sql("UPDATE support_jobs SET assigned_to = NULL WHERE assigned_to = ?"),
                                   (user_id,))

    class MissionStore:
        """Missions administrators set, and the work people submit for an administrator to approve."""

        mission_columns = (
            "missions.id, missions.title, missions.details, missions.created_by, missions.is_open, missions.reward, "
            "missions.approval, missions.approval_note, missions.starts_on, missions.ends_on, missions.image, "
            f"users.username AS creator, {time_as('missions.created_at')}"
        )
        submission_columns = (
            "mission_submissions.id, mission_submissions.mission_id, mission_submissions.user_id, "
            "mission_submissions.body, mission_submissions.status, mission_submissions.review_note, "
            "users.username AS author, users.avatar AS author_avatar, reviewers.username AS reviewer, "
            f"{time_as('mission_submissions.created_at')}, {time_as('mission_submissions.updated_at', 'updated_at')}"
        )

        def all(self):
            """Every mission, open ones first and newest first, each with its submissions (oldest first)."""
            with notes_connection() as connection:
                missions = [dict(row) for row in connection.execute(
                    f"SELECT {self.mission_columns} FROM missions LEFT JOIN users ON users.id = missions.created_by "
                    "ORDER BY missions.is_open DESC, missions.id DESC"
                ).fetchall()]
                submissions = connection.execute(
                    f"SELECT {self.submission_columns} FROM mission_submissions "
                    "JOIN users ON users.id = mission_submissions.user_id "
                    "LEFT JOIN users reviewers ON reviewers.id = mission_submissions.reviewed_by "
                    "ORDER BY mission_submissions.id"
                ).fetchall()
            by_id = {mission["id"]: {**mission, "submissions": []} for mission in missions}
            for row in submissions:
                if row["mission_id"] in by_id:
                    by_id[row["mission_id"]]["submissions"].append(dict(row))
            return list(by_id.values())

        def mission(self, mission_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql(f"SELECT {self.mission_columns} FROM missions LEFT JOIN users ON users.id = missions.created_by "
                        "WHERE missions.id = ?"), (mission_id,)
                ).fetchone()
            return dict(row) if row else None

        def add(self, title, details, user_id, reward=0, approval="approved", starts_on="", ends_on="", image=""):
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("INSERT INTO missions (title, details, created_by, reward, approval, starts_on, ends_on, image) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)") + returning_id,
                    (title, details, user_id, reward, approval, starts_on, ends_on, image),
                )
                return cursor.fetchone()["id"] if returning_id else cursor.lastrowid

        def set_image(self, mission_id, image):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE missions SET image = ? WHERE id = ?"), (image, mission_id))

        def set_dates(self, mission_id, starts_on, ends_on):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE missions SET starts_on = ?, ends_on = ? WHERE id = ?"),
                                   (starts_on, ends_on, mission_id))

        def decide(self, mission_id, approval, note, reward):
            """An administrator's answer to a proposed mission."""
            with notes_connection() as connection:
                connection.execute(
                    sql("UPDATE missions SET approval = ?, approval_note = ?, reward = ? WHERE id = ?"),
                    (approval, note, reward, mission_id),
                )

        def set_open(self, mission_id, is_open):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE missions SET is_open = ? WHERE id = ?"), (1 if is_open else 0, mission_id))

        def delete(self, mission_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM mission_submissions WHERE mission_id = ?"), (mission_id,))
                connection.execute(sql("DELETE FROM missions WHERE id = ?"), (mission_id,))

        def submission(self, submission_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql(f"SELECT {self.submission_columns} FROM mission_submissions "
                        "JOIN users ON users.id = mission_submissions.user_id "
                        "LEFT JOIN users reviewers ON reviewers.id = mission_submissions.reviewed_by "
                        "WHERE mission_submissions.id = ?"), (submission_id,)
                ).fetchone()
            return dict(row) if row else None

        def active_submission(self, mission_id, user_id):
            """This person's submission that is waiting or approved, which blocks handing in another."""
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT id, status FROM mission_submissions WHERE mission_id = ? AND user_id = ? "
                        "AND status IN ('pending', 'approved')"), (mission_id, user_id)
                ).fetchone()
            return dict(row) if row else None

        def submit(self, mission_id, user_id, body):
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("INSERT INTO mission_submissions (mission_id, user_id, body) VALUES (?, ?, ?)") + returning_id,
                    (mission_id, user_id, body),
                )
                return cursor.fetchone()["id"] if returning_id else cursor.lastrowid

        def review(self, submission_id, status, note, reviewer_id):
            with notes_connection() as connection:
                connection.execute(
                    sql("UPDATE mission_submissions SET status = ?, review_note = ?, reviewed_by = ?, "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = ?"),
                    (status, note, reviewer_id, submission_id),
                )

        def delete_submission(self, submission_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM mission_submissions WHERE id = ?"), (submission_id,))

        def delete_user_content(self, user_id):
            """When an account is deleted, its submitted work goes; its missions stay for everyone else."""
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM mission_submissions WHERE user_id = ?"), (user_id,))
                connection.execute(sql("UPDATE mission_submissions SET reviewed_by = NULL WHERE reviewed_by = ?"),
                                   (user_id,))
                connection.execute(sql("UPDATE missions SET created_by = NULL WHERE created_by = ?"), (user_id,))

    class WalletStore:
        """Each person's points: a row for every deposit, transfer and reward, so the history explains the balance."""

        columns = (
            "wallet_entries.id, wallet_entries.user_id, wallet_entries.amount, wallet_entries.kind, "
            "wallet_entries.note, owners.username AS owner, others.username AS other, "
            f"{time_as('wallet_entries.created_at')}"
        )

        def lock(self, connection):
            """One change at a time, so two transfers can't both spend the same points."""
            if database_url:
                connection.execute("SELECT pg_advisory_xact_lock(4207302)")
            else:
                connection.execute("BEGIN IMMEDIATE")

        def _balance(self, connection, user_id):
            return connection.execute(
                sql("SELECT COALESCE(SUM(amount), 0) AS total FROM wallet_entries WHERE user_id = ?"), (user_id,)
            ).fetchone()["total"]

        def balance(self, user_id):
            with notes_connection() as connection:
                return self._balance(connection, user_id)

        def balances(self):
            """{user id: points} for everyone who has had points."""
            with notes_connection() as connection:
                rows = connection.execute(
                    "SELECT user_id, SUM(amount) AS total FROM wallet_entries GROUP BY user_id"
                ).fetchall()
            return {row["user_id"]: row["total"] for row in rows}

        def history(self, user_id=None, limit=WALLET_SHOWN):
            """Newest first: one person's entries, or everyone's when user_id is None."""
            where, values = ("WHERE wallet_entries.user_id = ? ", (user_id,)) if user_id is not None else ("", ())
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(f"SELECT {self.columns} FROM wallet_entries "
                        "LEFT JOIN users owners ON owners.id = wallet_entries.user_id "
                        "LEFT JOIN users others ON others.id = wallet_entries.other_id "
                        f"{where}ORDER BY wallet_entries.id DESC LIMIT {int(limit)}"), values
                ).fetchall()
            return [dict(row) for row in rows]

        def _add(self, connection, user_id, amount, kind, note, created_by, other_id=None):
            connection.execute(
                sql("INSERT INTO wallet_entries (user_id, amount, kind, other_id, note, created_by) "
                    "VALUES (?, ?, ?, ?, ?, ?)"),
                (user_id, amount, kind, other_id, note, created_by),
            )

        def deposit(self, user_id, amount, note, admin_id):
            """An administrator adds points (amount > 0) or takes them away (amount < 0, never below zero)."""
            with notes_connection() as connection:
                self.lock(connection)
                if amount < 0 and self._balance(connection, user_id) + amount < 0:
                    raise ValueError("They don't have that many points to take away.")
                self._add(connection, user_id, amount, "deposit" if amount > 0 else "withdraw", note, admin_id)

        def transfer(self, from_id, to_id, amount, note):
            with notes_connection() as connection:
                self.lock(connection)
                if self._balance(connection, from_id) < amount:
                    raise ValueError("You don't have enough points for that transfer.")
                self._add(connection, from_id, -amount, "transfer_out", note, from_id, to_id)
                self._add(connection, to_id, amount, "transfer_in", note, from_id, from_id)

        def reward(self, user_id, amount, note, admin_id):
            with notes_connection() as connection:
                self._add(connection, user_id, amount, "reward", note, admin_id)

        def stake(self, players, amount, note):
            """Takes a game's bet from every player at once, or from nobody if one can't cover it."""
            with notes_connection() as connection:
                self.lock(connection)
                for user_id in players:
                    if self._balance(connection, user_id) < amount:
                        raise ValueError(user_id)
                for user_id in players:
                    self._add(connection, user_id, -amount, "bet", note, user_id)

        def pay_out(self, payments, note):
            """Game winnings or returned bets: [(user id, amount, kind, other player's id)]."""
            with notes_connection() as connection:
                for user_id, amount, kind, other_id in payments:
                    if user_id and amount:
                        self._add(connection, user_id, amount, kind, note, None, other_id)

        offer_columns = "id, title, details, price, stock, is_active, image"

        def offers(self, active_only=False):
            where = "WHERE is_active = 1 " if active_only else ""
            with notes_connection() as connection:
                rows = connection.execute(
                    f"SELECT {self.offer_columns} FROM wallet_offers {where}ORDER BY is_active DESC, price, id"
                ).fetchall()
            return [dict(row) for row in rows]

        def offer(self, offer_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql(f"SELECT {self.offer_columns} FROM wallet_offers WHERE id = ?"), (offer_id,)
                ).fetchone()
            return dict(row) if row else None

        def add_offer(self, title, price, stock, admin_id, details="", image=""):
            with notes_connection() as connection:
                connection.execute(
                    sql("INSERT INTO wallet_offers (title, details, price, stock, created_by, image) "
                        "VALUES (?, ?, ?, ?, ?, ?)"),
                    (title, details, price, stock, admin_id, image),
                )

        def set_offer_image(self, offer_id, image):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE wallet_offers SET image = ? WHERE id = ?"), (image, offer_id))

        def set_offer_active(self, offer_id, is_active):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE wallet_offers SET is_active = ? WHERE id = ?"),
                                   (1 if is_active else 0, offer_id))

        def delete_offer(self, offer_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM reward_goals WHERE offer_id = ?"), (offer_id,))
                connection.execute(sql("DELETE FROM wallet_offers WHERE id = ?"), (offer_id,))

        def goal(self, user_id):
            """The reward this person is saving for, or None."""
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT offer_id FROM reward_goals WHERE user_id = ?"), (user_id,)
                ).fetchone()
            return row["offer_id"] if row else None

        def set_goal(self, user_id, offer_id):
            """Pick the reward to save for; None clears the goal."""
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM reward_goals WHERE user_id = ?"), (user_id,))
                if offer_id is not None:
                    connection.execute(sql("INSERT INTO reward_goals (user_id, offer_id) VALUES (?, ?)"),
                                       (user_id, offer_id))

        def exchange(self, user_id, offer_id):
            """Spend points on an offer; the points leave the system. Returns the offer."""
            with notes_connection() as connection:
                self.lock(connection)
                row = connection.execute(
                    sql(f"SELECT {self.offer_columns} FROM wallet_offers WHERE id = ?"), (offer_id,)
                ).fetchone()
                if row is None or not row["is_active"]:
                    raise ValueError("That offer isn't available.")
                if row["stock"] == 0:
                    raise ValueError("That offer is sold out.")
                if self._balance(connection, user_id) < row["price"]:
                    raise ValueError("You don't have enough points for that exchange.")
                self._add(connection, user_id, -row["price"], "exchange", row["title"][:WALLET_NOTE], user_id)
                if row["stock"] > 0:
                    connection.execute(sql("UPDATE wallet_offers SET stock = stock - 1 WHERE id = ?"), (offer_id,))
                # Reaching the goal: the reward is theirs, so they can pick the next one.
                connection.execute(sql("DELETE FROM reward_goals WHERE user_id = ? AND offer_id = ?"),
                                   (user_id, offer_id))
            return dict(row)

        def economy(self, today=None):
            """Supply and demand for points across everyone: how many exist, are made, used up and change hands."""
            today = today or datetime.now(timezone.utc).date()
            with notes_connection() as connection:
                rows = connection.execute(
                    f"SELECT user_id, amount, kind, {time_as('created_at')} FROM wallet_entries"
                ).fetchall()
            period_start = (today - timedelta(days=WALLET_PERIOD_DAYS - 1)).isoformat()
            days = [(today - timedelta(days=back)).isoformat() for back in range(WALLET_TREND_DAYS - 1, -1, -1)]
            trend = {day: {"day": day, "created": 0, "used": 0} for day in days}
            balances = {}
            created = used = moved = 0
            for row in rows:
                balances[row["user_id"]] = balances.get(row["user_id"], 0) + row["amount"]
                day = row["created_at"][:10]
                key = ("created" if row["kind"] in WALLET_CREATED
                       else "used" if row["kind"] in WALLET_USED else None)
                if day >= period_start:
                    if key == "created":
                        created += row["amount"]
                    elif key == "used":
                        used -= row["amount"]
                    elif row["kind"] == "transfer_in":
                        moved += row["amount"]
                if key and day in trend:
                    trend[day][key] += abs(row["amount"])
            supply = sum(balances.values())
            holders = [points for points in balances.values() if points > 0]
            if not created and not used:
                reading = "quiet"
            elif used > created * 1.2:
                reading = "demand"  # people use points up faster than they are made: points are scarce
            elif created > used * 2:
                reading = "supply"  # far more points are made than used: they pile up
            else:
                reading = "balanced"
            return {
                "supply": supply, "holders": len(holders),
                "average": supply // len(holders) if holders else 0,
                "top_share": round(100 * max(holders) / supply) if holders and supply else 0,
                "created": created, "used": used, "moved": moved, "net": created - used,
                "velocity": round(moved / supply, 2) if supply else 0,
                "reading": reading, "trend": list(trend.values()),
                "trend_max": max([1] + [max(day["created"], day["used"]) for day in trend.values()]),
            }

        def delete_user_content(self, user_id):
            """When an account is deleted, its points go; the other side of its transfers keeps theirs."""
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM wallet_entries WHERE user_id = ?"), (user_id,))
                connection.execute(sql("UPDATE wallet_entries SET other_id = NULL WHERE other_id = ?"), (user_id,))
                connection.execute(sql("UPDATE wallet_entries SET created_by = NULL WHERE created_by = ?"), (user_id,))
                connection.execute(sql("UPDATE wallet_offers SET created_by = NULL WHERE created_by = ?"), (user_id,))
                connection.execute(sql("DELETE FROM reward_goals WHERE user_id = ?"), (user_id,))

    class QuestStore:
        """Daily quests and the rewards people claim for them."""

        quest_columns = "id, title, action, target, reward, needs_approval, is_active"
        claim_columns = (
            "quest_claims.id, quest_claims.quest_id, quest_claims.user_id, quest_claims.day, quest_claims.status, "
            "quest_claims.note, quests.title AS quest_title, quests.reward, users.username AS author, "
            f"{time_as('quest_claims.created_at')}"
        )

        def all(self, active_only=False):
            where = "WHERE is_active = 1 " if active_only else ""
            with notes_connection() as connection:
                rows = connection.execute(
                    f"SELECT {self.quest_columns} FROM quests {where}ORDER BY is_active DESC, id"
                ).fetchall()
            return [dict(row) for row in rows]

        def quest(self, quest_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql(f"SELECT {self.quest_columns} FROM quests WHERE id = ?"), (quest_id,)
                ).fetchone()
            return dict(row) if row else None

        def add(self, title, action, target, reward, needs_approval, admin_id):
            with notes_connection() as connection:
                connection.execute(
                    sql("INSERT INTO quests (title, action, target, reward, needs_approval, created_by) "
                        "VALUES (?, ?, ?, ?, ?, ?)"),
                    (title, action, target, reward, 1 if needs_approval else 0, admin_id),
                )

        def set_active(self, quest_id, is_active):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE quests SET is_active = ? WHERE id = ?"), (1 if is_active else 0, quest_id))

        def delete(self, quest_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM quest_claims WHERE quest_id = ?"), (quest_id,))
                connection.execute(sql("DELETE FROM quests WHERE id = ?"), (quest_id,))

        def _claims(self, where, params):
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(f"SELECT {self.claim_columns} FROM quest_claims JOIN quests ON quests.id = quest_claims.quest_id "
                        f"JOIN users ON users.id = quest_claims.user_id WHERE {where} ORDER BY quest_claims.id"),
                    params,
                ).fetchall()
            return [dict(row) for row in rows]

        def claims_on(self, user_id, day):
            """{quest_id: claim} for this person's claims on this day."""
            return {claim["quest_id"]: claim for claim in self._claims("quest_claims.user_id = ? AND day = ?",
                                                                       (user_id, day))}

        def pending(self):
            return self._claims("quest_claims.status = 'pending'", ())

        def claim(self, claim_id):
            claims = self._claims("quest_claims.id = ?", (claim_id,))
            return claims[0] if claims else None

        def add_claim(self, quest_id, user_id, day, status):
            with notes_connection() as connection:
                connection.execute(
                    sql("INSERT INTO quest_claims (quest_id, user_id, day, status) VALUES (?, ?, ?, ?)"),
                    (quest_id, user_id, day, status),
                )

        def review(self, claim_id, status, note, admin_id):
            """Decides a waiting claim; False if someone else already did."""
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("UPDATE quest_claims SET status = ?, note = ?, reviewed_by = ? WHERE id = ? AND status = 'pending'"),
                    (status, note, admin_id, claim_id),
                )
            return cursor.rowcount > 0

        def delete_user_content(self, user_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM quest_claims WHERE user_id = ?"), (user_id,))
                connection.execute(sql("UPDATE quests SET created_by = NULL WHERE created_by = ?"), (user_id,))

    class GameStore:
        """Thai checkers games. The position is kept as JSON; "version" goes up with every change, so two
        moves sent at the same moment can't both be played."""

        columns = (
            "games.id, games.mode, games.level, games.white_id, games.black_id, games.bet, games.status, "
            "games.winner, games.ending, games.state, games.version, games.room_minutes, games.move_seconds, "
            "whites.username AS white, "
            f"blacks.username AS black, {time_as('games.created_at')}, {time_as('games.updated_at', 'updated_at')}"
        )

        def _rows(self, where, values=(), limit=50):
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(f"SELECT {self.columns} FROM games LEFT JOIN users whites ON whites.id = games.white_id "
                        f"LEFT JOIN users blacks ON blacks.id = games.black_id WHERE {where} "
                        f"ORDER BY games.id DESC LIMIT {int(limit)}"), values
                ).fetchall()
            games = []
            for row in rows:
                game = dict(row)
                game["state"] = json.loads(game["state"])
                games.append(game)
            return games

        def get(self, game_id):
            games = self._rows("games.id = ?", (game_id,), 1)
            return games[0] if games else None

        def waiting(self):
            return self._rows("games.status = 'waiting'")

        def live(self):
            return self._rows("games.status = 'playing'")

        def recent(self, user_id, limit=10):
            return self._rows("games.status IN ('finished', 'cancelled') AND (games.white_id = ? OR games.black_id = ?)",
                              (user_id, user_id), limit)

        def create(self, mode, white_id, level="", bet=0, room_minutes=0, move_seconds=0):
            status = "playing" if mode == "bot" else "waiting"
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("INSERT INTO games (mode, level, white_id, bet, status, state, room_minutes, move_seconds) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)") + returning_id,
                    (mode, level, white_id, bet, status, json.dumps(checkers.new_state()), room_minutes, move_seconds),
                )
                return cursor.fetchone()["id"] if returning_id else cursor.lastrowid

        def update(self, game, **changes):
            """Saves changes if nobody changed the game since it was read; False if somebody did."""
            if "state" in changes:
                changes["state"] = json.dumps(changes["state"])
            names = ", ".join(f"{name} = ?" for name in changes)
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql(f"UPDATE games SET {names}, version = version + 1, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = ? AND version = ?"),
                    (*changes.values(), game["id"], game["version"]),
                )
            return cursor.rowcount == 1

        def delete_user_content(self, user_id):
            """A deleted account's unfinished games end; finished ones stay for the other player's history."""
            with notes_connection() as connection:
                connection.execute(sql("UPDATE games SET status = 'cancelled' WHERE status IN ('waiting', 'playing') "
                                       "AND (white_id = ? OR black_id = ?)"), (user_id, user_id))

    class AnnouncementStore:
        """Messages administrators float at the top of every page."""

        columns = (
            "announcements.id, announcements.message, announcements.level, announcements.is_active, "
            f"users.username AS creator, {time_as('announcements.created_at')}"
        )

        def _rows(self, where="", limit=None):
            with notes_connection() as connection:
                rows = connection.execute(
                    f"SELECT {self.columns} FROM announcements LEFT JOIN users ON users.id = announcements.created_by "
                    f"{where}ORDER BY announcements.id DESC" + (f" LIMIT {int(limit)}" if limit else "")
                ).fetchall()
            return [dict(row) for row in rows]

        def all(self):
            return self._rows()

        def active(self):
            """The newest turned-on announcements, most important first."""
            order = list(ANNOUNCEMENT_LEVELS)
            items = self._rows("WHERE announcements.is_active = 1 ", ANNOUNCEMENTS_SHOWN)
            return sorted(items, key=lambda item: -order.index(item["level"]) if item["level"] in order else 0)

        def get(self, announcement_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT id, message, level, is_active FROM announcements WHERE id = ?"), (announcement_id,)
                ).fetchone()
            return dict(row) if row else None

        def add(self, message, level, user_id):
            with notes_connection() as connection:
                connection.execute(
                    sql("INSERT INTO announcements (message, level, created_by) VALUES (?, ?, ?)"),
                    (message, level, user_id),
                )

        def set_active(self, announcement_id, active):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE announcements SET is_active = ? WHERE id = ?"),
                                   (1 if active else 0, announcement_id))

        def delete(self, announcement_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM announcements WHERE id = ?"), (announcement_id,))

        def delete_user_content(self, user_id):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE announcements SET created_by = NULL WHERE created_by = ?"), (user_id,))

    class FileStore:
        """Owner, Private or Public, and download count of the files in Files, keyed by their path."""

        def _under(self, path):
            # The item itself and everything inside it, when it's a folder.
            return "(path = ? OR substr(path, 1, ?) = ?)", (path, len(path) + 1, path + "/")

        def for_paths(self, paths):
            paths = list(paths)
            if not paths:
                return {}
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(
                        "SELECT file_meta.path, file_meta.user_id, file_meta.visibility, file_meta.downloads, "
                        "users.username AS owner FROM file_meta LEFT JOIN users ON users.id = file_meta.user_id "
                        f"WHERE file_meta.path IN ({placeholders(paths)})"
                    ),
                    paths,
                ).fetchall()
            return {row["path"]: dict(row) for row in rows}

        def get(self, path):
            return self.for_paths([path]).get(path)

        def inside(self, path):
            """Every file with an owner or a count inside a folder."""
            where, params = self._under(path)
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(f"SELECT path, user_id, visibility, downloads FROM file_meta WHERE {where}"), params
                ).fetchall()
            return [dict(row) for row in rows]

        def claim(self, path, user_id, visibility):
            """A new or replaced file belongs to whoever uploaded it; the download count carries on."""
            with notes_connection() as connection:
                connection.execute(
                    sql(
                        "INSERT INTO file_meta (path, user_id, visibility) VALUES (?, ?, ?) ON CONFLICT (path) "
                        "DO UPDATE SET user_id = excluded.user_id, visibility = excluded.visibility"
                    ),
                    (path, user_id, visibility),
                )

        def set_visibility(self, path, visibility):
            with notes_connection() as connection:
                connection.execute(
                    sql(
                        "INSERT INTO file_meta (path, visibility) VALUES (?, ?) ON CONFLICT (path) "
                        "DO UPDATE SET visibility = excluded.visibility"
                    ),
                    (path, visibility),
                )

        def count_download(self, path):
            with notes_connection() as connection:
                connection.execute(
                    sql(
                        "INSERT INTO file_meta (path, downloads) VALUES (?, 1) ON CONFLICT (path) "
                        "DO UPDATE SET downloads = file_meta.downloads + 1"
                    ),
                    (path,),
                )

        def move(self, old, new):
            """A renamed file or folder keeps its owners and counts."""
            where, params = self._under(old)
            new_where, new_params = self._under(new)
            with notes_connection() as connection:
                connection.execute(sql(f"DELETE FROM file_meta WHERE {new_where}"), new_params)
                connection.execute(
                    sql(f"UPDATE file_meta SET path = ? || substr(path, ?) WHERE {where}"),
                    (new, len(old) + 1, *params),
                )

        def remove(self, path):
            where, params = self._under(path)
            with notes_connection() as connection:
                connection.execute(sql(f"DELETE FROM file_meta WHERE {where}"), params)

        def delete_user_content(self, user_id):
            """A deleted account's files stay; private ones can then be opened only by administrators."""
            with notes_connection() as connection:
                connection.execute(sql("UPDATE file_meta SET user_id = NULL WHERE user_id = ?"), (user_id,))

    class UserStore:
        """Accounts for signing in. Passwords are stored only as salted hashes."""

        columns = (f"id, username, password_hash, is_admin, is_active, avatar, bio, prefs, "
                   f"{timestamp_select.format('created_at')}")

        def count(self):
            with notes_connection() as connection:
                return connection.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]

        def all(self):
            with notes_connection() as connection:
                rows = connection.execute(f"SELECT {self.columns} FROM users ORDER BY LOWER(username)").fetchall()
            return [dict(row) for row in rows]

        def get(self, user_id):
            with notes_connection() as connection:
                row = connection.execute(sql(f"SELECT {self.columns} FROM users WHERE id = ?"), (user_id,)).fetchone()
            return dict(row) if row else None

        def by_name(self, username):
            with notes_connection() as connection:
                row = connection.execute(
                    sql(f"SELECT {self.columns} FROM users WHERE LOWER(username) = LOWER(?)"), (username,)
                ).fetchone()
            return dict(row) if row else None

        def add(self, username, password, is_admin=False, is_active=True):
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("INSERT INTO users (username, password_hash, is_admin, is_active) VALUES (?, ?, ?, ?)")
                    + returning_id,
                    (username, generate_password_hash(password), 1 if is_admin else 0, 1 if is_active else 0),
                )
                return cursor.fetchone()["id"] if returning_id else cursor.lastrowid

        def activate(self, user_id):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE users SET is_active = 1 WHERE id = ?"), (user_id,))

        def set_profile(self, user_id, bio, avatar):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE users SET bio = ?, avatar = ? WHERE id = ?"), (bio, avatar, user_id))

        def set_prefs(self, user_id, prefs):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE users SET prefs = ? WHERE id = ?"), (json.dumps(prefs), user_id))

        def set_admin(self, user_id, is_admin):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE users SET is_admin = ? WHERE id = ?"), (1 if is_admin else 0, user_id))

        def admin_ids(self):
            return [user["id"] for user in self.all() if user["is_admin"] and user["is_active"]]

        def set_password(self, user_id, password):
            with notes_connection() as connection:
                connection.execute(
                    sql("UPDATE users SET password_hash = ? WHERE id = ?"), (generate_password_hash(password), user_id)
                )

        def delete(self, user_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM users WHERE id = ?"), (user_id,))

    def saved_prefs(user):
        try:
            prefs = json.loads(user.get("prefs") or "{}")
        except ValueError:
            prefs = {}
        return prefs if isinstance(prefs, dict) else {}

    def user_prefs(user):
        prefs = saved_prefs(user)
        return {"mute": [k for k in prefs.get("mute", []) if k in NOTIFY_KINDS], "popups": prefs.get("popups", True),
                "show_balance": prefs.get("show_balance", True),
                "theme": prefs.get("theme") if prefs.get("theme") in THEMES else "auto",
                "language": prefs.get("language") if prefs.get("language") in LANGUAGES else DEFAULT_LANGUAGE}

    def update_prefs(user, **changes):
        """Save some choices without forgetting the others."""
        user_store.set_prefs(user["id"], {**saved_prefs(user), **changes})

    class NotificationStore:
        """Alerts for each person (comments, likes, mentions, new members...), read or not yet read."""

        columns = (
            "notifications.id, notifications.kind, notifications.message, notifications.link, "
            "notifications.post_id, notifications.is_read, users.username AS actor, "
            f"{time_as('notifications.created_at')}"
        )

        def add(self, user_ids, actor_id, kind, message, link="", post_id=None):
            targets = sorted({uid for uid in user_ids if uid and uid != actor_id})
            if not targets:
                return
            if kind in NOTIFY_KINDS:  # Leave out people who turned this kind off.
                with notes_connection() as connection:
                    rows = connection.execute(
                        sql(f"SELECT id, prefs FROM users WHERE id IN ({placeholders(targets)})"), targets
                    ).fetchall()
                muted = {row["id"] for row in rows if kind in user_prefs(dict(row))["mute"]}
                targets = [uid for uid in targets if uid not in muted]
            with notes_connection() as connection:
                for user_id in targets:
                    connection.execute(
                        sql(
                            "INSERT INTO notifications (user_id, actor_id, kind, message, link, post_id) "
                            "VALUES (?, ?, ?, ?, ?, ?)"
                        ),
                        (user_id, actor_id, kind, message[:300], link, post_id),
                    )

        def for_user(self, user_id, unread_only=False, after_id=0, limit=100):
            with notes_connection() as connection:
                rows = connection.execute(
                    sql(
                        f"SELECT {self.columns} FROM notifications "
                        "LEFT JOIN users ON users.id = notifications.actor_id "
                        "WHERE notifications.user_id = ? AND notifications.id > ?"
                        + (" AND notifications.is_read = 0" if unread_only else "")
                        + f" ORDER BY notifications.id DESC LIMIT {int(limit)}"
                    ),
                    (user_id, after_id),
                ).fetchall()
            return [dict(row) for row in rows]

        def get(self, user_id, notification_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql(
                        f"SELECT {self.columns} FROM notifications "
                        "LEFT JOIN users ON users.id = notifications.actor_id "
                        "WHERE notifications.user_id = ? AND notifications.id = ?"
                    ),
                    (user_id, notification_id),
                ).fetchone()
            return dict(row) if row else None

        def unread_count(self, user_id):
            with notes_connection() as connection:
                return connection.execute(
                    sql("SELECT COUNT(*) AS n FROM notifications WHERE user_id = ? AND is_read = 0"), (user_id,)
                ).fetchone()["n"]

        def latest_id(self, user_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT MAX(id) AS n FROM notifications WHERE user_id = ?"), (user_id,)
                ).fetchone()
            return row["n"] or 0

        def set_read(self, user_id, notification_id, read=True):
            with notes_connection() as connection:
                connection.execute(
                    sql("UPDATE notifications SET is_read = ? WHERE user_id = ? AND id = ?"),
                    (1 if read else 0, user_id, notification_id),
                )

        def read_all(self, user_id):
            with notes_connection() as connection:
                connection.execute(
                    sql("UPDATE notifications SET is_read = 1 WHERE user_id = ? AND is_read = 0"), (user_id,)
                )

        def read_for_post(self, user_id, post_id):
            """Opening a post counts as reading the alerts about it."""
            with notes_connection() as connection:
                connection.execute(
                    sql("UPDATE notifications SET is_read = 1 WHERE user_id = ? AND post_id = ? AND is_read = 0"),
                    (user_id, post_id),
                )

        def clear_read(self, user_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM notifications WHERE user_id = ? AND is_read = 1"), (user_id,))

    class FeedStore:
        """Posts with text, photos and videos that members share, with likes and comments."""

        post_columns = (
            "feed_posts.id, feed_posts.user_id, feed_posts.body, users.username AS author, users.avatar AS author_avatar, "
            f"{time_as('feed_posts.created_at')}"
        )

        def posts(self, viewer_id, before_id=None, post_id=None, user_id=None, limit=15):
            where, params = [], []
            if user_id is not None:
                where.append("feed_posts.user_id = ?")
                params.append(user_id)
            if post_id is not None:
                where.append("feed_posts.id = ?")
                params.append(post_id)
            if before_id:
                where.append("feed_posts.id < ?")
                params.append(before_id)
            with notes_connection() as connection:
                posts = [
                    dict(row)
                    for row in connection.execute(
                        sql(
                            f"SELECT {self.post_columns} FROM feed_posts "
                            "JOIN users ON users.id = feed_posts.user_id"
                            + (" WHERE " + " AND ".join(where) if where else "")
                            + f" ORDER BY feed_posts.id DESC LIMIT {int(limit)}"
                        ),
                        params,
                    ).fetchall()
                ]
                if not posts:
                    return []
                ids = [post["id"] for post in posts]
                marks = placeholders(ids)
                media = connection.execute(
                    sql(f"SELECT id, post_id, kind, mime FROM feed_media WHERE post_id IN ({marks}) "
                        "ORDER BY position, id"), ids
                ).fetchall()
                likes = connection.execute(
                    sql(f"SELECT feed_likes.post_id, feed_likes.user_id, users.username FROM feed_likes "
                        f"JOIN users ON users.id = feed_likes.user_id WHERE feed_likes.post_id IN ({marks}) "
                        "ORDER BY LOWER(users.username)"), ids
                ).fetchall()
                comment_time = time_as("feed_comments.created_at")
                comments = connection.execute(
                    sql(f"SELECT feed_comments.id, feed_comments.post_id, feed_comments.user_id, feed_comments.body, "
                        f"users.username AS author, users.avatar AS author_avatar, {comment_time} FROM feed_comments "
                        f"JOIN users ON users.id = feed_comments.user_id WHERE feed_comments.post_id IN ({marks}) "
                        "ORDER BY feed_comments.id"), ids
                ).fetchall()
            by_id = {post["id"]: {**post, "media": [], "likers": [], "liked": False, "comments": []} for post in posts}
            for row in media:
                by_id[row["post_id"]]["media"].append(dict(row))
            for row in likes:
                post = by_id[row["post_id"]]
                post["likers"].append(row["username"])
                post["liked"] = post["liked"] or row["user_id"] == viewer_id
            for row in comments:
                by_id[row["post_id"]]["comments"].append(dict(row))
            return [by_id[post_id] for post_id in ids]

        def post(self, post_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql(f"SELECT {self.post_columns} FROM feed_posts JOIN users ON users.id = feed_posts.user_id "
                        "WHERE feed_posts.id = ?"), (post_id,)
                ).fetchone()
            return dict(row) if row else None

        def add_post(self, user_id, body, media):
            """media: [(kind, stored name, mime)] already saved in the media folder."""
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("INSERT INTO feed_posts (user_id, body) VALUES (?, ?)") + returning_id, (user_id, body)
                )
                post_id = cursor.fetchone()["id"] if returning_id else cursor.lastrowid
                for position, (kind, stored, mime) in enumerate(media):
                    connection.execute(
                        sql("INSERT INTO feed_media (post_id, kind, stored, mime, position) VALUES (?, ?, ?, ?, ?)"),
                        (post_id, kind, stored, mime, position),
                    )
            return post_id

        def edit_post(self, post_id, body):
            with notes_connection() as connection:
                connection.execute(sql("UPDATE feed_posts SET body = ? WHERE id = ?"), (body, post_id))

        def stats(self, user_id):
            """Posts and likes received, for a profile."""
            with notes_connection() as connection:
                posts = connection.execute(
                    sql("SELECT COUNT(*) AS n FROM feed_posts WHERE user_id = ?"), (user_id,)).fetchone()["n"]
                likes = connection.execute(
                    sql("SELECT COUNT(*) AS n FROM feed_likes JOIN feed_posts ON feed_posts.id = feed_likes.post_id "
                        "WHERE feed_posts.user_id = ?"), (user_id,)).fetchone()["n"]
            return {"posts": posts, "likes": likes}

        def post_counts(self):
            with notes_connection() as connection:
                rows = connection.execute("SELECT user_id, COUNT(*) AS n FROM feed_posts GROUP BY user_id").fetchall()
            return {row["user_id"]: row["n"] for row in rows}

        def media(self, media_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT id, post_id, kind, stored, mime FROM feed_media WHERE id = ?"), (media_id,)
                ).fetchone()
            return dict(row) if row else None

        def delete_post(self, post_id):
            with notes_connection() as connection:
                stored = [row["stored"] for row in connection.execute(
                    sql("SELECT stored FROM feed_media WHERE post_id = ?"), (post_id,)).fetchall()]
                for table in ("feed_media", "feed_comments", "feed_likes", "notifications"):
                    connection.execute(sql(f"DELETE FROM {table} WHERE post_id = ?"), (post_id,))
                connection.execute(sql("DELETE FROM feed_posts WHERE id = ?"), (post_id,))
            for name in stored:
                (feed_media_dir / name).unlink(missing_ok=True)

        def toggle_like(self, post_id, user_id):
            """Return True when the post is now liked by this person."""
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("DELETE FROM feed_likes WHERE post_id = ? AND user_id = ?"), (post_id, user_id)
                )
                if cursor.rowcount:
                    return False
                connection.execute(sql("INSERT INTO feed_likes (post_id, user_id) VALUES (?, ?)"), (post_id, user_id))
                return True

        def like_count(self, post_id):
            with notes_connection() as connection:
                return connection.execute(
                    sql("SELECT COUNT(*) AS n FROM feed_likes WHERE post_id = ?"), (post_id,)
                ).fetchone()["n"]

        def add_comment(self, post_id, user_id, body):
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("INSERT INTO feed_comments (post_id, user_id, body) VALUES (?, ?, ?)") + returning_id,
                    (post_id, user_id, body),
                )
                return cursor.fetchone()["id"] if returning_id else cursor.lastrowid

        def comment(self, comment_id):
            with notes_connection() as connection:
                row = connection.execute(
                    sql("SELECT id, post_id, user_id, body FROM feed_comments WHERE id = ?"), (comment_id,)
                ).fetchone()
            return dict(row) if row else None

        def commenter_ids(self, post_id):
            with notes_connection() as connection:
                rows = connection.execute(
                    sql("SELECT DISTINCT user_id FROM feed_comments WHERE post_id = ?"), (post_id,)
                ).fetchall()
            return [row["user_id"] for row in rows]

        def delete_comment(self, comment_id):
            with notes_connection() as connection:
                connection.execute(sql("DELETE FROM feed_comments WHERE id = ?"), (comment_id,))

        def delete_user_content(self, user_id):
            """When an account is deleted, its posts, comments, likes and alerts go too."""
            with notes_connection() as connection:
                post_ids = [row["id"] for row in connection.execute(
                    sql("SELECT id FROM feed_posts WHERE user_id = ?"), (user_id,)).fetchall()]
            for post_id in post_ids:
                self.delete_post(post_id)
            with notes_connection() as connection:
                for table in ("feed_comments", "feed_likes", "notifications"):
                    connection.execute(sql(f"DELETE FROM {table} WHERE user_id = ?"), (user_id,))
                connection.execute(sql("UPDATE notifications SET actor_id = NULL WHERE actor_id = ?"), (user_id,))

    user_store = UserStore()
    app.extensions["users"] = user_store

    file_store = FileStore()
    app.extensions["files"] = file_store

    notification_store = NotificationStore()
    app.extensions["notifications"] = notification_store

    feed_store = FeedStore()
    app.extensions["feed"] = feed_store

    request_store = RequestStore()
    app.extensions["requests"] = request_store

    mission_store = MissionStore()
    app.extensions["missions"] = mission_store

    support_store = SupportStore()
    app.extensions["support"] = support_store

    wallet_store = WalletStore()
    quest_store = QuestStore()
    game_store = GameStore()
    app.extensions["games"] = game_store
    app.extensions["quests"] = quest_store
    app.extensions["wallet"] = wallet_store

    announcement_store = AnnouncementStore()
    app.extensions["announcements"] = announcement_store

    settings_store = SettingsStore()
    app.extensions["settings"] = settings_store
    chat.use_settings(settings_store.get)
    chat.use_error_log(chat_error_log.add)

    def parse_note_time(value):
        # Both backends store UTC as "YYYY-MM-DD HH:MM:SS".
        return datetime.strptime(value[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)

    @app.template_filter("note_iso")
    def note_iso(value):
        return parse_note_time(value).isoformat().replace("+00:00", "Z")

    @app.template_filter("note_short_date")
    def note_short_date(value):
        moment = parse_note_time(value)
        if moment.date() == datetime.now(timezone.utc).date():
            return moment.strftime("%H:%M")
        return moment.strftime("%Y-%m-%d")

    @app.template_filter("note_long_date")
    def note_long_date(value):
        moment = parse_note_time(value)
        return f"{moment.day} {moment.strftime('%B %Y')} at {moment.strftime('%H:%M')} UTC"

    def relative_path(value):
        value = value or ""
        if "\x00" in value or value.startswith(("/", "\\")):
            abort(400, "Invalid path.")
        value = value.replace("\\", "/")
        parts = value.split("/")
        if any(part in (".", "..") for part in parts):
            abort(400, "Invalid path.")
        if parts and len(parts[0]) >= 2 and parts[0][1] == ":":
            abort(400, "Invalid path.")
        return Path(*[part for part in parts if part])

    def resolve_path(value):
        relative = relative_path(value)
        target = (root / relative).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            abort(400, "Invalid path.")

        current = root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                abort(400, "Symbolic links are not supported.")
        return target

    def normalized_relative(value):
        path = relative_path(value)
        return path.as_posix() if path.parts else ""

    def csrf_token():
        if "_csrf_token" not in session:
            session["_csrf_token"] = secrets.token_urlsafe(32)
        return session["_csrf_token"]

    app.jinja_env.globals["csrf_token"] = csrf_token

    # ---------------------------------------------------------------- sign-in

    # public_play: songs and videos anyone on the LAN can open by link, without signing in (1.79.0).
    PUBLIC_ENDPOINTS = {"static", "healthz", "login", "setup", "register", "public_play"}
    failed_logins = {}  # address -> times of recent failed sign-ins
    signups = {}  # address -> times of recent sign-ups

    def signup_mode():
        mode = settings_store.get("SIGNUP_MODE")
        return mode if mode in SIGNUP_MODES else "approval"

    def too_many_failures(address):
        recent = [t for t in failed_logins.get(address, []) if time.time() - t < 600]
        failed_logins[address] = recent
        return len(recent) >= 8

    def safe_next(target):
        # Only paths on this site, never another host ("//evil.example" or "https://…").
        return target if target and target.startswith("/") and not target.startswith("//") else url_for("feed")

    def sign_in(user):
        session.clear()
        regenerate = getattr(app.session_interface, "regenerate", None)
        if regenerate:
            try:
                regenerate(session)  # A new session id, so an old one can't be reused.
            except Exception:
                pass
        session["user_id"] = user["id"]
        session.permanent = True

    @app.context_processor
    def account_context():
        user = g.get("user")
        alerts = {}
        if user:
            try:
                alerts = {"unread_alerts": notification_store.unread_count(user["id"]),
                          "latest_alert": notification_store.latest_id(user["id"]),
                          "alert_popups": user_prefs(user)["popups"]}
            except Exception:  # The top bar must never break a page.
                app.logger.exception("Could not count notifications")
            try:
                if user_prefs(user)["show_balance"]:
                    alerts["wallet_balance"] = wallet_store.balance(user["id"])
            except Exception:
                app.logger.exception("Could not load the wallet balance")
            try:
                alerts["announcements"] = announcement_store.active()
            except Exception:
                app.logger.exception("Could not load announcements")
        prefs = user_prefs(user) if user else {"theme": "auto", "language": DEFAULT_LANGUAGE}
        language = prefs["language"]
        return {"current_user": user, "announcement_levels": ANNOUNCEMENT_LEVELS, "theme": prefs["theme"],
                "lang": language, "t": lambda text, **values: translate(text, language, **values), **alerts}

    @app.before_request
    def require_login():
        g.user = None
        user_id = session.get("user_id")
        if user_id is not None:
            g.user = user_store.get(user_id)
            if g.user is None or not g.user["is_active"]:
                g.user = None
                session.pop("user_id", None)  # The account was deleted or is waiting for approval.
        if g.user or request.endpoint in PUBLIC_ENDPOINTS:
            return None
        if user_store.count() == 0:
            return redirect(url_for("setup"))
        # Scripts (chat, PDF editor) get a plain error they can show; pages go to the sign-in form.
        wants_json = request.headers.get("X-CSRF-Token") or request.accept_mimetypes.best == "application/json"
        if wants_json or request.path == "/chat/send":
            return jsonify(error="You've been signed out. Reload the page and sign in again."), 401
        target = request.full_path if request.method == "GET" else (request.referrer or "/")
        return redirect(url_for("login", next=target.rstrip("?")))

    def admin_required():
        if not (g.user and g.user["is_admin"]):
            abort(403, "Only an administrator can open this page.")

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        """The very first visit creates the administrator account."""
        if user_store.count():
            return redirect(url_for("login"))
        error = None
        username = ""
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            error = check_new_account(username, password, request.form.get("confirm", ""))
            if not error:
                user_id = user_store.add(username, password, is_admin=True)
                sign_in(user_store.get(user_id))
                flash(f"Welcome, {username}! You're the administrator: add other people on the Settings page.", "success")
                return redirect(url_for("feed"), code=303)
        return render_template("auth.html", mode="setup", error=error, username=username), (400 if error else 200)

    def check_new_account(username, password, confirm, check_name=True):
        if check_name and not USERNAME.fullmatch(username):
            return "Use 2 to 40 letters, numbers, dots, dashes, underscores or @ for the username."
        if check_name and user_store.by_name(username):
            return "That username is taken."
        if len(password) < MIN_PASSWORD:
            return f"Use at least {MIN_PASSWORD} characters for the password."
        if password != confirm:
            return "The two passwords don't match."
        return None

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if user_store.count() == 0:
            return redirect(url_for("setup"))
        next_page = safe_next(request.values.get("next", ""))
        if g.user:
            return redirect(next_page)
        error = None
        username = ""
        if request.method == "POST":
            address = request.remote_addr or "?"
            username = request.form.get("username", "").strip()
            user = user_store.by_name(username)
            if too_many_failures(address):
                error = "Too many wrong passwords. Wait 10 minutes and try again."
            elif user and check_password_hash(user["password_hash"], request.form.get("password", "")):
                failed_logins.pop(address, None)
                if not user["is_active"]:
                    error = "Your account is waiting for an administrator to approve it. Try again later."
                else:
                    sign_in(user)
                    return redirect(next_page, code=303)
            else:
                failed_logins.setdefault(address, []).append(time.time())
                error = "Wrong username or password."
        return render_template("auth.html", mode="login", error=error, username=username, next=next_page,
                               signup=signup_mode()), (401 if error else 200)

    @app.route("/register", methods=["GET", "POST"])
    def register():
        """The sign-up page: anyone can make an account unless an administrator turned it off."""
        if user_store.count() == 0:
            return redirect(url_for("setup"))
        if g.user:
            return redirect(url_for("feed"))
        mode = signup_mode()
        if mode == "off":
            flash("Sign-up is turned off. Ask an administrator to add you.", "error")
            return redirect(url_for("login"), code=303)
        error = None
        username = ""
        if request.method == "POST":
            address = request.remote_addr or "?"
            recent = [t for t in signups.get(address, []) if time.time() - t < 3600]
            signups[address] = recent
            username = request.form.get("username", "").strip()
            if len(recent) >= 5:
                error = "Too many new accounts from this device. Try again in an hour."
            else:
                error = check_new_account(username, request.form.get("password", ""), request.form.get("confirm", ""))
            if not error:
                recent.append(time.time())
                active = mode == "open"
                user_id = user_store.add(username, request.form["password"], is_active=active)
                notification_store.add(
                    user_store.admin_ids(), user_id, "signup",
                    f"{username} signed up." + ("" if active else " Approve or remove the account on Settings."),
                    url_for("settings_section", section="users"),
                )
                if active:
                    sign_in(user_store.get(user_id))
                    flash(f"Welcome, {username}! Your account is ready.", "success")
                    return redirect(url_for("feed"), code=303)
                flash("Thanks! Your account was created. You can sign in once an administrator approves it.", "success")
                return redirect(url_for("login"), code=303)
        return render_template("auth.html", mode="register", error=error, username=username,
                               approval=mode == "approval"), (400 if error else 200)

    @app.post("/logout")
    def logout():
        session.clear()
        flash("You've signed out.", "success")
        return redirect(url_for("login"), code=303)

    @app.route("/account", methods=["GET", "POST"])
    def account():
        error = None
        if request.method == "GET":
            return redirect(url_for("settings_section", section="account"))
        if request.method == "POST":
            if not check_password_hash(g.user["password_hash"], request.form.get("current", "")):
                error = "Your current password is not right."
            else:
                error = check_new_account("", request.form.get("password", ""), request.form.get("confirm", ""),
                                          check_name=False)
            if not error:
                user_store.set_password(g.user["id"], request.form["password"])
                flash("Your password was changed.", "success")
                return redirect(url_for("settings_section", section="account", _anchor="password"), code=303)
        return render_settings("account", 400, password_error=error, **section_context("account"))

    @app.post("/settings/users")
    def add_user():
        admin_required()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        error = check_new_account(username, password, password)
        if error:
            flash(error, "error")
        else:
            user_store.add(username, password, is_admin=bool(request.form.get("is_admin")))
            flash(f"Added {username}. Give them their password; they can change it under their name at the top.",
                  "success")
        return redirect(url_for("settings_section", section="users"), code=303)

    @app.post("/settings/users/<int:user_id>/password")
    def reset_password(user_id):
        admin_required()
        user = user_store.get(user_id)
        password = request.form.get("password", "")
        if user is None:
            flash("That account no longer exists.", "error")
        elif len(password) < MIN_PASSWORD:
            flash(f"Use at least {MIN_PASSWORD} characters for the password.", "error")
        else:
            user_store.set_password(user_id, password)
            flash(f"New password set for {user['username']}.", "success")
        return redirect(url_for("settings_section", section="users"), code=303)

    @app.post("/settings/users/<int:user_id>/approve")
    def approve_user(user_id):
        admin_required()
        user = user_store.get(user_id)
        if user is None:
            flash("That account no longer exists.", "error")
        else:
            user_store.activate(user_id)
            notification_store.add([user_id], g.user["id"], "approved",
                                   "Your account was approved. Welcome!", url_for("feed"))
            flash(f"Approved {user['username']}. They can sign in now.", "success")
        return redirect(url_for("settings_section", section="users"), code=303)

    @app.post("/settings/users/<int:user_id>/admin")
    def toggle_admin(user_id):
        admin_required()
        user = user_store.get(user_id)
        make_admin = request.form.get("is_admin") == "1"
        if user is None:
            flash("That account no longer exists.", "error")
        elif not make_admin and user["id"] == g.user["id"]:
            flash("You can't remove your own administrator rights. Ask another administrator.", "error")
        elif make_admin and not user["is_active"]:
            flash("Approve the account first.", "error")
        else:
            user_store.set_admin(user_id, make_admin)
            flash(f"{user['username']} is {'now an administrator' if make_admin else 'no longer an administrator'}.",
                  "success")
        return redirect(url_for("settings_section", section="users"), code=303)

    @app.post("/settings/signup")
    def save_signup_mode():
        admin_required()
        mode = request.form.get("mode", "")
        if mode not in SIGNUP_MODES:
            flash("Choose who can sign up.", "error")
        else:
            settings_store.save({"SIGNUP_MODE": mode})
            flash("Sign-up setting saved.", "success")
        return redirect(url_for("settings_section", section="users"), code=303)

    @app.post("/settings/users/<int:user_id>/delete")
    def delete_user(user_id):
        admin_required()
        user = user_store.get(user_id)
        admins = [u for u in user_store.all() if u["is_admin"]]
        if user is None:
            flash("That account no longer exists.", "error")
        elif user["id"] == g.user["id"]:
            flash("You can't delete your own account while signed in to it.", "error")
        elif user["is_admin"] and len(admins) <= 1:
            flash("Keep at least one administrator.", "error")
        else:
            feed_store.delete_user_content(user_id)
            chat_store.delete_user_content(user_id)
            mission_store.delete_user_content(user_id)
            support_store.delete_user_content(user_id)
            quest_store.delete_user_content(user_id)
            for game in game_store.live():  # The other player gets their bet back.
                if game["bet"] and user_id in (game["white_id"], game["black_id"]):
                    other_id = game["black_id"] if game["white_id"] == user_id else game["white_id"]
                    wallet_store.pay_out([(other_id, game["bet"], "bet_refund", None)], f"Thai checkers #{game['id']}")
            game_store.delete_user_content(user_id)
            wallet_store.delete_user_content(user_id)
            announcement_store.delete_user_content(user_id)
            file_store.delete_user_content(user_id)
            invalidate_notes(user_id)
            remove_avatar(user["avatar"])
            user_store.delete(user_id)
            flash(f"Deleted {user['username']}.", "success")
        return redirect(url_for("settings_section", section="users"), code=303)

    @app.before_request
    def validate_csrf():
        if request.method == "POST":
            # Forms send the token as a field; the PDF editor's JSON requests send a header.
            supplied = request.form.get("_csrf_token") or request.headers.get("X-CSRF-Token", "")
            if not hmac.compare_digest(supplied, session.get("_csrf_token", "")):
                abort(400, "Invalid form token. Reload the page and try again.")

    @app.get("/healthz")
    def healthz():
        """For Docker's health check: the database and Redis must both answer."""
        problems = []
        try:
            with notes_connection() as connection:
                connection.execute("SELECT 1").fetchone()
        except Exception as error:
            problems.append(f"database: {error}")
        if cache is not None:
            try:
                cache.ping()
            except cache_errors as error:
                problems.append(f"redis: {error}")
        if problems:
            return jsonify(status="error", problems=problems), 503
        return jsonify(status="ok")

    def file_modified_label(stamp, today):
        moment = datetime.fromtimestamp(stamp)
        if moment.date() == today:
            return moment.strftime("%H:%M")
        if moment.year == today.year:
            return f"{moment:%b} {moment.day}"
        return f"{moment:%b} {moment.day}, {moment.year}"

    file_thumb_dir = Path(app.config["NOTES_DATABASE"]).expanduser().parent / "thumbs"

    def file_thumbnail(target, size):
        """A JPEG preview of a picture in Files, at most size px across, kept until the picture changes; None if unreadable."""
        stat = target.stat()
        if stat.st_size > FILE_THUMB_MAX_BYTES:
            return None
        key = f"{target.relative_to(root).as_posix()}\0{stat.st_mtime_ns}\0{stat.st_size}\0{size}"
        cached = file_thumb_dir / f"{hashlib.sha256(key.encode()).hexdigest()[:40]}.jpg"
        if cached.is_file():
            return cached
        from PIL import Image, ImageOps, UnidentifiedImageError
        from pillow_heif import register_heif_opener

        register_heif_opener()
        try:
            with Image.open(target) as image:
                image.draft("RGB", (size, size))  # JPEGs decode at a smaller size straight away.
                image = ImageOps.exif_transpose(image)
                image.thumbnail((size, size), Image.LANCZOS)
                image = image.convert("RGBA")
                flat = Image.new("RGB", image.size, "white")  # See-through parts become white.
                flat.paste(image, mask=image.getchannel("A"))
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
            return None
        file_thumb_dir.mkdir(parents=True, exist_ok=True)
        partial = file_thumb_dir / f"{cached.stem}.{secrets.token_hex(4)}.tmp"
        flat.save(partial, "JPEG", quality=82)
        partial.replace(cached)
        return cached

    def picture_details(target):
        """Width, height and, when the photo says so, when it was taken and on what camera."""
        from PIL import Image, UnidentifiedImageError
        from pillow_heif import register_heif_opener

        register_heif_opener()
        try:
            with Image.open(target) as image:
                width, height = image.size
                exif = image.getexif()
                orientation = exif.get(0x0112)
                taken = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)
                camera = " ".join(str(exif.get(tag) or "").strip("\0 ") for tag in (0x010F, 0x0110)).strip()
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
            return {}
        if orientation in (5, 6, 7, 8):  # Turned on its side; it shows the other way round.
            width, height = height, width
        details = {"dimensions": f"{width:,} × {height:,} px"}
        if taken:
            try:
                details["taken"] = datetime.strptime(str(taken).strip("\0 "), "%Y:%m:%d %H:%M:%S").strftime("%b %d, %Y %H:%M")
            except ValueError:
                pass
        if camera:
            details["camera"] = camera[:80]
        return details

    def file_details(value):
        """Everything the Details panel on the Files page shows about one file or folder."""
        target = resolve_path(value)
        relative = normalized_relative(value)
        if not relative or not (target.is_file() or target.is_dir()):
            abort(404)
        meta = file_store.get(relative) if target.is_file() else None
        if target.is_file() and not file_visible(meta):
            abort(404)
        stat = target.stat()
        kind = file_kind(target)
        location = PurePosixPath(relative).parent.as_posix()
        details = {
            "name": target.name,
            "path": relative,
            "is_dir": target.is_dir(),
            "kind": kind,
            "icon": FILE_KINDS[kind][1],
            "kind_label": FILE_KINDS[kind][0],
            "extension": target.suffix.lstrip(".").upper(),
            "mime": None if target.is_dir() else mimetypes.guess_type(target.name)[0],
            "size": None if target.is_dir() else stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%b %d, %Y %H:%M"),
            "location": "" if location == "." else location,
            "owner": meta["owner"] if meta else None,
            "mine": bool(meta and meta["user_id"] == g.user["id"]),
            "private": bool(meta and meta["visibility"] == "private"),
            "downloads": meta["downloads"] if meta else 0,
            "thumb": None,
            "media": kind if kind in ("audio", "video") and target.is_file() else None,
            "play_link": play_link(relative, target, meta),
        }
        if target.is_dir():
            children = [child for child in target.iterdir() if not child.is_symlink()]
            files = [child.relative_to(root).as_posix() for child in children if child.is_file()]
            metas = file_store.for_paths(files)
            details["folders"] = sum(1 for child in children if child.is_dir())
            details["files"] = sum(1 for path in files if file_visible(metas.get(path)))
        elif file_has_thumb(target):
            details.update(picture_details(target))
            details["thumb"] = url_for("file_thumb", relative=relative, size="large", v=int(stat.st_mtime))
        return details

    def play_link(relative, target, meta):
        """The no-sign-in address of a public song or video (request #53), else None."""
        if not (target.is_file() and file_kind(target) in ("audio", "video")):
            return None
        if meta is not None and meta["visibility"] == "private":
            return None
        return url_for("public_play", relative=relative, _external=True)

    @app.get("/down/play/<path:relative>")
    def public_play(relative):
        """Plays a public song or video for anyone with the link, even on a PC that isn't signed in.
        Only audio and video, and never private files, so the link can't open anything else."""
        target = resolve_path(relative)
        relative = normalized_relative(relative)
        if not target.is_file() or file_kind(target) not in ("audio", "video"):
            abort(404)
        meta = file_store.get(relative)
        if meta is not None and meta["visibility"] == "private":
            abort(404)
        # Inline with ranges, so a browser or a player like VLC can stream it and jump around.
        return send_file(target, mimetype=MEDIAZ_TYPES.get(target.suffix.lower()), conditional=True)

    @app.get("/files/thumb/<path:relative>")
    def file_thumb(relative):
        """A small preview of a picture; it doesn't count as a download."""
        target = resolve_path(relative)
        relative = normalized_relative(relative)
        if not target.is_file() or not file_has_thumb(target):
            abort(404)
        if not file_visible(file_store.get(relative)):
            abort(404)
        thumb = file_thumbnail(target, FILE_THUMB_SIZES.get(request.args.get("size"), FILE_THUMB_SIZES["small"]))
        if thumb is None:
            abort(404)
        # The link carries the picture's time, so a changed picture gets a new address.
        response = send_file(thumb, mimetype="image/jpeg", max_age=7 * 24 * 3600)
        response.headers["Cache-Control"] = "private, max-age=604800"
        return response

    def chosen_file_option(arg, session_key, choices, default):
        """Sort and view stick: the one in the link, else the one this person chose last time."""
        asked = request.args.get(arg, "")
        if asked in choices:
            session[session_key] = asked
        chosen = session.get(session_key, default)
        return chosen if chosen in choices else default

    @app.get("/files")
    def index():
        relative = relative_path(request.args.get("path", ""))
        directory = resolve_path(relative.as_posix() if relative.parts else "")
        if not directory.is_dir():
            abort(404)

        query = " ".join(request.args.get("q", "").split())[:100]
        kind_filter = request.args.get("type", "")
        kind_filter = kind_filter if kind_filter in FILE_KINDS else ""
        mine_only = request.args.get("owner") == "me"
        sort = chosen_file_option("sort", "files_sort", FILE_SORTS, "name")
        order = chosen_file_option("order", "files_order", ("asc", "desc"), "asc")
        view = chosen_file_option("view", "files_view", FILE_VIEWS, "list")

        # Search looks through every folder below this one, like Drive; otherwise just this folder.
        if query:
            needle = query.casefold()
            items = [item for item in directory.rglob("*")
                     if needle in item.name.casefold() and not item.is_symlink()]
        else:
            items = [item for item in directory.iterdir() if not item.is_symlink()]
        metas = file_store.for_paths(item.relative_to(root).as_posix() for item in items if item.is_file())
        today = datetime.now().date()
        entries = []
        for item in items:
            item_relative = item.relative_to(root).as_posix()
            meta = metas.get(item_relative)
            if item.is_file() and not file_visible(meta):
                continue  # Someone else's private file.
            kind = file_kind(item)
            if kind_filter and kind != kind_filter:
                continue
            if mine_only and not (meta and meta["user_id"] == g.user["id"]):
                continue
            stat = item.stat()
            location = PurePosixPath(item_relative).parent.as_posix()
            entries.append(
                {
                    "name": item.name,
                    "path": item_relative,
                    "is_dir": item.is_dir(),
                    "kind": kind,
                    "icon": FILE_KINDS[kind][1],
                    "size": stat.st_size if item.is_file() else None,
                    "mtime": stat.st_mtime,
                    "modified": file_modified_label(stat.st_mtime, today),
                    "location": "" if location == "." else location,
                    "owner": meta["owner"] if meta else None,
                    "mine": bool(meta and meta["user_id"] == g.user["id"]),
                    "private": bool(meta and meta["visibility"] == "private"),
                    "downloads": meta["downloads"] if meta else 0,
                    "can_manage": item.is_dir() or file_manageable(meta),
                    "can_share": item.is_file() and file_shareable(meta),
                    "thumb": url_for("file_thumb", relative=item_relative, v=int(stat.st_mtime))
                    if item.is_file() and file_has_thumb(item) else None,
                    "play_link": play_link(item_relative, item, meta),
                }
            )
        sort_keys = {"name": lambda e: e["name"].casefold(), "modified": lambda e: e["mtime"],
                     "size": lambda e: (e["size"] or 0, e["name"].casefold())}
        entries.sort(key=sort_keys[sort], reverse=order == "desc")
        entries.sort(key=lambda e: not e["is_dir"])  # Folders first, like Drive.
        truncated = len(entries) > FILE_SEARCH_LIMIT if query else False
        if truncated:
            entries = entries[:FILE_SEARCH_LIMIT]

        info = file_details(request.args["info"]) if request.args.get("info") else None
        current = relative.as_posix() if relative.parts else ""
        parent = PurePosixPath(current).parent.as_posix() if current else None
        if parent == ".":
            parent = ""
        return render_template(
            "index.html",
            entries=entries,
            info=info,
            current=current,
            parent=parent,
            query=query,
            kind_filter=kind_filter,
            mine_only=mine_only,
            sort=sort,
            order=order,
            view=view,
            truncated=truncated,
            kinds={key: (label, icon) for key, (label, icon, _) in FILE_KINDS.items()},
            sorts=FILE_SORTS,
            folder_count=sum(1 for e in entries if e["is_dir"]),
            file_count=sum(1 for e in entries if not e["is_dir"]),
            total_size=sum(e["size"] or 0 for e in entries),
        )

    @app.get("/updates")
    def updates():
        entries = UPDATE_LOG
        query = request.args.get("q", "").strip()[:100]
        if query:
            needle = query.lower()
            matches = []
            for entry in entries:
                if needle in entry["version"].lower() or needle in entry["date"]:
                    matches.append(entry)
                    continue
                changes = [change for change in entry["changes"] if needle in change.lower()]
                if changes:
                    matches.append({**entry, "changes": changes})
            entries = matches
        requests_all = request_store.all()
        counts = {status: sum(1 for r in requests_all if r["status"] == status) for status in REQUEST_STATUSES}
        shown_status = request.args.get("status", "")
        shown_status = shown_status if shown_status in REQUEST_STATUSES else ""
        shown = [r for r in requests_all if not shown_status or r["status"] == shown_status]
        if query:
            needle = query.lower()
            shown = [r for r in shown if needle in r["title"].lower() or needle in r["details"].lower()
                     or needle in r["requested_by"].lower() or needle == r["done_version"]]
        notes_page = paginate(entries, request.args.get("page"), chosen_page_size("per", "updates_per_page"))
        requests_page = paginate(shown, request.args.get("rpage"), chosen_page_size("rper", "requests_per_page"))
        return render_template(
            "updates.html", entries=notes_page["items"], notes_page=notes_page, query=query,
            requests=requests_page["items"], requests_page=requests_page, page_sizes=PAGE_SIZES, counts=counts,
            total=len(requests_all), shown_status=shown_status, statuses=REQUEST_STATUSES,
            kinds=REQUEST_KINDS, form=session.pop("request_form", None),
        )

    @app.post("/updates/requests")
    def add_request():
        kind = request.form.get("kind", "feature")
        title = " ".join(request.form.get("title", "").split())
        details = request.form.get("details", "").strip().replace("\r\n", "\n")
        requested_by = " ".join(request.form.get("requested_by", "").split())
        error = None
        if kind not in REQUEST_KINDS:
            error = "Choose what kind of request this is."
        elif not title:
            error = "Give the request a short title."
        elif len(title) > 120 or len(details) > 4000 or len(requested_by) > 60:
            error = "Keep the title under 120 characters, details under 4,000, and the name under 60."
        if error:
            flash(error, "error")
            session["request_form"] = {"kind": kind, "title": title, "details": details, "requested_by": requested_by}
            return redirect(url_for("updates", _anchor="requests"), code=303)
        request_store.add(kind, title, details, requested_by)
        notification_store.add(user_store.admin_ids(), g.user["id"], "request",
                               f"{g.user['username']} sent a request: “{title}”", url_for("updates", _anchor="requests"))
        flash("Thanks! Your request was added. Its status shows here as it's worked on.", "success")
        return redirect(url_for("updates", _anchor="requests"), code=303)

    def update_request_status(item, status, actor, note=""):
        """Sets a request's status and tells the person who asked. Done records the app version."""
        request_store.set_status(item["id"], status, APP_VERSION if status == "done" else "",
                                 actor["username"] if status == "queued" else item["sent_by"], note)
        requester = user_store.by_name(item["requested_by"]) if item["requested_by"] else None
        if requester and status != item["status"]:
            notification_store.add([requester["id"]], actor["id"] if actor else None, "request",
                                   f"Your request “{item['title']}” is now {REQUEST_STATUSES[status].lower()}.",
                                   url_for("updates", _anchor="requests"))

    @app.cli.command("claude-next")
    def claude_next():
        """Prints the oldest request sent to Claude as JSON (nothing if there is none).

        Used by scripts/claude-worker.sh. A request whose sender is no longer an
        administrator is put back to Waiting instead.
        """
        while (item := request_store.next_queued()) is not None:
            sender = user_store.by_name(item["sent_by"])
            if sender and sender["is_admin"] and sender["is_active"]:
                print(json.dumps(item, ensure_ascii=False))
                return
            with app.test_request_context():
                update_request_status(item, "open", None, "Not sent: only an administrator can send requests to Claude.")

    @app.cli.command("claude-status")
    @click.argument("request_id", type=int)
    @click.argument("status", type=click.Choice(list(REQUEST_STATUSES)))
    @click.option("--note", default="", help="Shown under the request, such as Claude's summary.")
    def claude_status(request_id, status, note):
        """Sets a request's status from scripts/claude-worker.sh, notifying the requester."""
        item = request_store.get(request_id)
        if item is None:
            raise click.ClickException(f"Request {request_id} does not exist.")
        with app.test_request_context():
            update_request_status(item, status, user_store.by_name(item["sent_by"]), note[:2000])

    @app.post("/updates/requests/<int:request_id>/status")
    def request_status(request_id):
        item = request_store.get(request_id)
        status = request.form.get("status", "")
        if item is None or status not in REQUEST_STATUSES:
            flash("That request no longer exists." if item is None else "Choose a status.", "error")
            return redirect(url_for("updates", _anchor="requests"), code=303)
        # Sending to Claude changes the app's code, so only administrators can do it.
        if status == "queued" and not g.user["is_admin"]:
            flash("Only an administrator can send a request to Claude.", "error")
            return redirect(url_for("updates", _anchor="requests"), code=303)
        update_request_status(item, status, g.user)
        flash(f"“{item['title']}” is now {REQUEST_STATUSES[status].lower()}.", "success")
        return redirect(url_for("updates", status=request.form.get("shown_status") or None,
                                rpage=request.form.get("shown_page") or None, _anchor="requests"), code=303)

    @app.post("/updates/requests/<int:request_id>/delete")
    def delete_request(request_id):
        if request_store.get(request_id) is not None:
            request_store.delete(request_id)
            flash("Request deleted.", "success")
        return redirect(url_for("updates", status=request.form.get("shown_status") or None,
                                rpage=request.form.get("shown_page") or None, _anchor="requests"), code=303)

    # --------------------------------------------------------------- missions

    def mission_text(name, limit=MISSION_TEXT_LIMIT):
        return request.form.get(name, "").strip().replace("\r\n", "\n")[:limit + 1]

    @app.get("/help")
    def help_page():
        # Thai readers get HELP_TOPICS_TH; other languages read the English topics for now.
        local = HELP_TOPICS_TH if user_prefs(g.user)["language"] == "th" else {}
        topics = [
            {**topic, **local.get(topic["key"], {})} for topic in HELP_TOPICS
        ]
        topics = [{**topic, "admin": topic.get("admin", []) if g.user["is_admin"] else []} for topic in topics]
        return render_template("help.html", topics=topics, help_version=HELP_VERSION, latest=UPDATE_LOG[0])

    @app.get("/missions")
    def missions():
        user = g.user
        # Proposals are seen only by the person who proposed them and by administrators.
        everything = [m for m in mission_store.all()
                      if m["approval"] == "approved" or user["is_admin"] or m["created_by"] == user["id"]]
        today = quest_day()[0]
        for mission in everything:
            mission.update(mission_phase(mission, today))
            mine = [item for item in mission["submissions"] if item["user_id"] == user["id"]]
            mission["mine"] = mine
            mission["can_submit"] = (mission["approval"] == "approved" and bool(mission["is_open"])
                                     and mission["phase"] == "running") and not any(
                item["status"] in ("pending", "approved") for item in mine)
            mission["approved"] = sum(1 for item in mission["submissions"] if item["status"] == "approved")
        live = [m for m in everything if m["approval"] == "approved"]
        waiting = [{**item, "mission_title": mission["title"]} for mission in live
                   for item in mission["submissions"] if item["status"] == "pending"] if user["is_admin"] else []
        quests = quest_context(user)
        balance = wallet_store.balance(user["id"])
        goal_id = wallet_store.goal(user["id"])
        rewards = []
        for offer in wallet_store.offers(active_only=True):
            offer["progress"] = min(100, 100 * max(balance, 0) // offer["price"])
            offer["needed"] = max(0, offer["price"] - balance)
            offer["is_goal"] = offer["id"] == goal_id
            rewards.append(offer)
        rewards.sort(key=lambda offer: not offer["is_goal"])  # the goal first, the rest by price
        return render_template(
            "missions.html", **quests, missions=[m for m in live if m["is_open"] and m["phase"] != "ended"],
            closed=[m for m in live if not m["is_open"] or m["phase"] == "ended"], waiting=waiting,
            proposals=[m for m in everything if m["approval"] == "proposed"],
            declined=[m for m in everything if m["approval"] == "declined" and m["created_by"] == user["id"]],
            statuses=MISSION_STATUSES, approvals=MISSION_APPROVALS, form=session.pop("mission_form", None),
            rewards=rewards, balance=balance, goal=next((offer for offer in rewards if offer["is_goal"]), None),
        )

    @app.post("/missions/goal")
    def mission_goal():
        """Pick a reward to save points for, or clear the goal."""
        offer_id = request.form.get("offer_id", "").strip()
        if not offer_id:
            wallet_store.set_goal(g.user["id"], None)
            flash("Goal removed.", "success")
        else:
            offer = wallet_store.offer(int(offer_id)) if offer_id.isdigit() else None
            if offer is None or not offer["is_active"]:
                flash("That reward isn't available.", "error")
            else:
                wallet_store.set_goal(g.user["id"], offer["id"])
                flash(f"Your goal is {offer['title']} for {offer['price']:,} points. Missions and quests get you there.",
                      "success")
        return redirect(url_for("missions", _anchor="goals"), code=303)

    def mission_dates():
        """(starts_on, ends_on, error) from the form; each date is optional, as YYYY-MM-DD."""
        dates = []
        for name in ("starts_on", "ends_on"):
            value = request.form.get(name, "").strip()
            if value:
                try:
                    value = datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
                except ValueError:
                    return "", "", "Enter dates as YYYY-MM-DD."
            dates.append(value)
        if dates[0] and dates[1] and dates[1] < dates[0]:
            return "", "", "The end date can't be before the start date."
        return dates[0], dates[1], None

    def mission_phase(mission, today):
        """Whether a mission's dates have begun: upcoming, running or ended, with a short label."""
        starts, ends = mission["starts_on"], mission["ends_on"]
        days = lambda value: (datetime.strptime(value, "%Y-%m-%d") - datetime.strptime(today, "%Y-%m-%d")).days
        if starts and today < starts:
            left = days(starts)
            return {"phase": "upcoming", "phase_label": "Starts tomorrow" if left == 1 else f"Starts in {left} days"}
        if ends and today > ends:
            return {"phase": "ended", "phase_label": "Ended"}
        if ends:
            left = days(ends)
            return {"phase": "running", "phase_label": "Last day today" if left == 0
                    else "Ends tomorrow" if left == 1 else f"{left} days left"}
        return {"phase": "running", "phase_label": ""}

    @app.template_filter("mission_date")
    def mission_date(value):
        return datetime.strptime(value, "%Y-%m-%d").strftime("%-d %b %Y") if value else ""

    @app.post("/missions/<int:mission_id>/dates")
    def mission_set_dates(mission_id):
        admin_required()
        mission = mission_store.mission(mission_id)
        starts_on, ends_on, error = mission_dates()
        if mission is None:
            flash("That mission no longer exists.", "error")
        elif error:
            flash(error, "error")
        else:
            mission_store.set_dates(mission_id, starts_on, ends_on)
            flash(f"Dates saved for “{mission['title']}”.", "success")
        return redirect(url_for("missions", _anchor=f"mission-{mission_id}"), code=303)

    @app.post("/missions")
    def create_mission():
        """Administrators add missions; anyone else proposes one for an administrator to approve."""
        title = " ".join(request.form.get("title", "").split())
        details = mission_text("details")
        reward = wallet_amount(request.form.get("reward", ""), allow_zero=True)
        starts_on, ends_on, date_error = mission_dates()
        error = None
        if not title:
            error = "Give the mission a short title."
        elif len(title) > 120 or len(details) > MISSION_TEXT_LIMIT:
            error = "Keep the title under 120 characters and the details under 4,000."
        elif reward is None:
            error = f"The reward is a whole number of points from 0 to {WALLET_MAX:,}."
        elif date_error:
            error = date_error
        image = ""
        upload = request.files.get("image")
        if not error and upload and upload.filename:
            try:
                image = save_mission_image(upload)
            except ValueError as image_error:
                error = str(image_error)
        if error:
            flash(error, "error")
            session["mission_form"] = {"title": title[:120], "details": details[:MISSION_TEXT_LIMIT],
                                       "reward": request.form.get("reward", "")[:12],
                                       "starts_on": request.form.get("starts_on", "")[:10],
                                       "ends_on": request.form.get("ends_on", "")[:10]}
            return redirect(url_for("missions"), code=303)
        if not g.user["is_admin"]:
            mission_id = mission_store.add(title, details, g.user["id"], reward, "proposed", starts_on, ends_on, image)
            notification_store.add(user_store.admin_ids(), g.user["id"], "mission",
                                   f"{g.user['username']} proposed a mission: “{title}”",
                                   url_for("missions", _anchor="mission-proposals"))
            flash("Mission proposed. An administrator will approve it or decline it with a note.", "success")
            return redirect(url_for("missions", _anchor=f"mission-{mission_id}"), code=303)
        mission_store.add(title, details, g.user["id"], reward, "approved", starts_on, ends_on, image)
        announce_mission(title, g.user["id"])
        flash("Mission added. Everyone can now submit their work for it.", "success")
        return redirect(url_for("missions"), code=303)

    def announce_mission(title, actor_id):
        everyone = [user["id"] for user in user_store.all() if user["is_active"]]
        actor = user_store.get(actor_id)
        notification_store.add(everyone, actor_id, "mission",
                               f"{actor['username'] if actor else 'An administrator'} set a new mission: “{title}”",
                               url_for("missions"))

    @app.post("/missions/<int:mission_id>/decide")
    def mission_decide(mission_id):
        admin_required()
        mission = mission_store.mission(mission_id)
        decision = request.form.get("decision", "")
        note = mission_text("note", 1000)[:1000]
        reward = wallet_amount(request.form.get("reward", ""), allow_zero=True)
        if mission is None:
            flash("That mission no longer exists.", "error")
        elif mission["approval"] != "proposed":
            flash("That mission was already decided.", "error")
        elif decision not in ("approved", "declined"):
            flash("Choose Approve or Decline.", "error")
        elif decision == "declined" and not note:
            flash("Say why when declining a mission.", "error")
        elif reward is None:
            flash(f"The reward is a whole number of points from 0 to {WALLET_MAX:,}.", "error")
        else:
            mission_store.decide(mission_id, decision, note, reward)
            if decision == "approved":
                notification_store.add([mission["created_by"]], g.user["id"], "mission",
                                       f"{g.user['username']} approved your mission “{mission['title']}”",
                                       url_for("missions", _anchor=f"mission-{mission_id}"))
                announce_mission(mission["title"], mission["created_by"])
                flash(f"“{mission['title']}” approved. Everyone can now submit their work for it.", "success")
            else:
                notification_store.add([mission["created_by"]], g.user["id"], "mission",
                                       f"{g.user['username']} declined your mission “{mission['title']}”: {note}",
                                       url_for("missions", _anchor=f"mission-{mission_id}"))
                flash(f"“{mission['title']}” declined.", "success")
        return redirect(url_for("missions", _anchor="mission-proposals"), code=303)

    @app.post("/missions/<int:mission_id>/open")
    def mission_open(mission_id):
        admin_required()
        mission = mission_store.mission(mission_id)
        if mission is None:
            flash("That mission no longer exists.", "error")
        else:
            is_open = request.form.get("open") == "1"
            mission_store.set_open(mission_id, is_open)
            flash(f"“{mission['title']}” is {'open again' if is_open else 'closed: no new work can be submitted'}.",
                  "success")
        return redirect(url_for("missions"), code=303)

    @app.post("/missions/<int:mission_id>/delete")
    def mission_delete(mission_id):
        mission = mission_store.mission(mission_id)
        if mission is not None and not g.user["is_admin"] and (
                mission["created_by"] != g.user["id"] or mission["approval"] == "approved"):
            abort(403, "You can only withdraw your own mission before it's approved.")
        if mission is not None:
            mission_store.delete(mission_id)
            remove_mission_image(mission["image"])
            flash("Mission deleted, with the work submitted for it." if mission["approval"] == "approved"
                  else "Mission proposal removed.", "success")
        return redirect(url_for("missions"), code=303)

    @app.post("/missions/<int:mission_id>/submit")
    def mission_submit(mission_id):
        mission = mission_store.mission(mission_id)
        body = mission_text("body")
        error = None
        if mission is None:
            error = "That mission no longer exists."
        elif mission["approval"] != "approved":
            error = "This mission hasn't been approved yet."
        elif not mission["is_open"]:
            error = "This mission is closed, so no new work can be submitted."
        elif mission_phase(mission, quest_day()[0])["phase"] == "upcoming":
            error = f"This mission starts on {mission_date(mission['starts_on'])}."
        elif mission_phase(mission, quest_day()[0])["phase"] == "ended":
            error = f"This mission ended on {mission_date(mission['ends_on'])}."
        elif mission_store.active_submission(mission_id, g.user["id"]):
            error = "You've already submitted work for this mission."
        elif not body:
            error = "Describe the work you did before submitting."
        elif len(body) > MISSION_TEXT_LIMIT:
            error = "Keep your submission under 4,000 characters."
        if error:
            flash(error, "error")
            return redirect(url_for("missions", _anchor=f"mission-{mission_id}"), code=303)
        mission_store.submit(mission_id, g.user["id"], body)
        notification_store.add(user_store.admin_ids(), g.user["id"], "mission",
                               f"{g.user['username']} submitted work for “{mission['title']}”",
                               url_for("missions", _anchor="mission-review"))
        flash("Submitted. An administrator will approve it or send it back with a note.", "success")
        return redirect(url_for("missions", _anchor=f"mission-{mission_id}"), code=303)

    @app.post("/missions/submissions/<int:submission_id>/review")
    def mission_review(submission_id):
        admin_required()
        item = mission_store.submission(submission_id)
        decision = request.form.get("decision", "")
        note = mission_text("note", 1000)[:1000]
        if item is None:
            flash("That submission no longer exists.", "error")
        elif decision not in ("approved", "returned"):
            flash("Choose Approve or Send back.", "error")
        elif decision == "returned" and not note:
            flash("Say what to change when sending work back.", "error")
        elif item["status"] == "approved":
            flash("That work is already approved.", "error")
        else:
            mission = mission_store.mission(item["mission_id"])
            mission_store.review(submission_id, decision, note, g.user["id"])
            what = "approved" if decision == "approved" else "sent back"
            paid = decision == "approved" and mission["reward"] > 0
            if paid:
                wallet_store.reward(item["user_id"], mission["reward"], mission["title"][:WALLET_NOTE], g.user["id"])
            notification_store.add([item["user_id"]], g.user["id"], "mission",
                                   f"{g.user['username']} {what} your work for “{mission['title']}”"
                                   + (f" and {mission['reward']:,} points went to your wallet" if paid else "")
                                   + (f": {note}" if note else ""),
                                   url_for("missions", _anchor=f"mission-{item['mission_id']}"))
            flash(f"{item['author']}'s work {what}"
                  + (f", and {mission['reward']:,} points went to their wallet." if paid else "."), "success")
        return redirect(url_for("missions", _anchor="mission-review"), code=303)

    @app.post("/missions/submissions/<int:submission_id>/delete")
    def mission_submission_delete(submission_id):
        item = mission_store.submission(submission_id)
        if item is None:
            flash("That submission no longer exists.", "error")
        elif not g.user["is_admin"] and (item["user_id"] != g.user["id"] or item["status"] == "approved"):
            abort(403, "You can only withdraw your own work before it's approved.")
        else:
            mission_store.delete_submission(submission_id)
            flash("Submission removed.", "success")
        return redirect(url_for("missions", _anchor=f"mission-{item['mission_id']}" if item else None), code=303)

    # ---------------------------------------------------------- IT support jobs

    def support_back(job_id=None):
        """Back to the list the person was looking at, at the job they changed."""
        show = request.form.get("show", "")
        return redirect(url_for("support", show=show if show in SUPPORT_VIEWS else None,
                                _anchor=f"job-{job_id}" if job_id else None), code=303)

    def support_job_or_flash(job_id):
        job = support_store.job(job_id)
        if job is None:
            flash("That job no longer exists.", "error")
        return job

    @app.get("/support")
    def support():
        user = g.user
        show = request.args.get("show", "active")
        if show not in SUPPORT_VIEWS:
            show = "active"
        jobs = support_store.all()
        groups = {
            "active": [job for job in jobs if job["status"] != "done"],
            "mine": [job for job in jobs if job["requested_by"] == user["id"]],
            "taken": [job for job in jobs if job["assigned_to"] == user["id"] and job["status"] != "done"],
            "done": [job for job in jobs if job["status"] == "done"],
            "all": jobs,
        }
        # Search and filters narrow the list being shown; the tab counts stay whole.
        query = " ".join(request.args.get("q", "").split())[:120]
        category = request.args.get("category", "")
        category = category if category in SUPPORT_CATEGORIES else ""
        priority = request.args.get("priority", "")
        priority = priority if priority in SUPPORT_PRIORITIES else ""
        needle = query.casefold()
        shown = [
            job for job in groups[show]
            if (not category or job["category"] == category) and (not priority or job["priority"] == priority)
            and (not needle or any(needle in (value or "").casefold() for value in (
                job["title"], job["details"], job["place"], job["requester"], job["helper"],
                support_ticket(job["id"]), f"#{job['id']}")))
        ]
        return render_template(
            "support.html", jobs=shown, show=show, views=SUPPORT_VIEWS,
            google_docs=google_docs.configured(chat.setting),
            google_sheet=chat.setting("SUPPORT_SHEET_LINK"),
            filters={"q": query, "category": category, "priority": priority},
            counts={key: len(items) for key, items in groups.items()},
            waiting=sum(1 for job in jobs if job["status"] == "open"),
            urgent=sum(1 for job in jobs if job["status"] == "open" and job["priority"] in ("urgent", "high")),
            statuses=SUPPORT_STATUSES, categories=SUPPORT_CATEGORIES, priorities=SUPPORT_PRIORITIES,
            priority_hints=SUPPORT_PRIORITY_HINTS, ticket=support_ticket,
            form=session.pop("support_form", None),
        )

    def support_form_fields():
        """The job form's fields, any new picture saved, and what's wrong with them (None when they're fine)."""
        fields = {
            "title": " ".join(request.form.get("title", "").split()),
            "details": request.form.get("details", "").strip().replace("\r\n", "\n"),
            "place": " ".join(request.form.get("place", "").split()),
            "category": request.form.get("category", "other"),
            "priority": request.form.get("priority", "normal"),
        }
        error = None
        if not fields["title"]:
            error = "Say in a few words what the problem is."
        elif len(fields["title"]) > 120 or len(fields["details"]) > SUPPORT_TEXT_LIMIT or len(fields["place"]) > 120:
            error = "Keep the title and place under 120 characters and the details under 4,000."
        elif fields["category"] not in SUPPORT_CATEGORIES or fields["priority"] not in SUPPORT_PRIORITIES:
            error = "Choose a kind of problem and how urgent it is from the lists."
        image = ""
        upload = request.files.get("image")
        if not error and upload and upload.filename:
            try:
                image = save_mission_image(upload)
            except ValueError as image_error:
                error = str(image_error)
        return fields, image, error

    def can_edit_support_job(job):
        """The person who asked can change their job until it's done; administrators can change any job."""
        return g.user["is_admin"] or (job["requested_by"] == g.user["id"] and job["status"] != "done")

    @app.post("/support")
    def support_create():
        """Anyone reports a problem; everyone on IT support (the administrators) is told about it."""
        fields, image, error = support_form_fields()
        title, details, place = fields["title"], fields["details"], fields["place"]
        category, priority = fields["category"], fields["priority"]
        if error:
            flash(error, "error")
            session["support_form"] = {"title": title[:120], "details": details[:SUPPORT_TEXT_LIMIT],
                                       "place": place[:120], "category": category[:20], "priority": priority[:20]}
            return redirect(url_for("support", _anchor="job-new"), code=303)
        job_id = support_store.add(title, details, category, priority, place, g.user["id"], image)
        notification_store.add(user_store.admin_ids(), g.user["id"], "support",
                               f"{g.user['username']} needs IT support"
                               + (f" ({SUPPORT_PRIORITIES[priority].lower()})" if priority in ("high", "urgent") else "")
                               + f": “{title}”", url_for("support", _anchor=f"job-{job_id}"))
        activity_log.add(g.user["id"], "support", "asked for help", title)
        support_sheet_later()
        flash("Job sent to IT support. You're notified when someone takes it and when it's done.", "success")
        return redirect(url_for("support", show="mine", _anchor=f"job-{job_id}"), code=303)

    @app.post("/support/<int:job_id>/edit")
    def support_edit(job_id):
        """Fix or add to a job: what's wrong, where, how urgent, and its picture."""
        job = support_job_or_flash(job_id)
        if job is None:
            return support_back()
        if not can_edit_support_job(job):
            abort(403, "Only the person who asked for help, or an administrator, can change a job.")
        fields, image, error = support_form_fields()
        if error:
            flash(error, "error")
            return support_back(job_id)
        if image or request.form.get("remove_image"):
            remove_mission_image(job["image"])
        else:
            image = job["image"]
        support_store.update(job_id, fields["title"], fields["details"], fields["category"], fields["priority"],
                             fields["place"], image)
        # Whoever is working on it hears about the change.
        if job["assigned_to"] and job["assigned_to"] != g.user["id"] and job["status"] != "done":
            notification_store.add([job["assigned_to"]], g.user["id"], "support",
                                   f"{g.user['username']} changed the IT support job “{fields['title']}”",
                                   url_for("support", show="taken", _anchor=f"job-{job_id}"))
        support_sheet_later()
        flash(f"“{fields['title']}” is updated.", "success")
        return support_back(job_id)

    def support_sheet(job):
        """The job sheet's title, label/value rows, text sections and picture (or None)."""
        rows = [
            ("Ticket", support_ticket(job["id"])),
            ("Status", SUPPORT_STATUSES.get(job["status"], job["status"])),
            ("How urgent", SUPPORT_PRIORITIES.get(job["priority"], job["priority"])),
            ("Kind of problem", SUPPORT_CATEGORIES.get(job["category"], job["category"])),
            ("Where", job["place"] or "–"),
            ("Asked by", f"{job['requester'] or 'a deleted account'} · {job['created_at'][:16]} UTC"),
            ("Done by" if job["status"] == "done" else "Working on it",
             (job["helper"] or "a deleted account")
             + (f" · {job['updated_at'][:16]} UTC" if job["status"] == "done" else "")),
        ]
        sections = [("Details", job["details"])]
        if job["status"] == "done":
            sections.append(("What was done", job["resolution"] or "–"))
        image = mission_image_dir / job["image"] if job["image"] and AVATAR_NAME.fullmatch(job["image"]) else None
        return f"IT support job: {job['title']}", rows, sections, image if image and image.is_file() else None

    @app.get("/support/<int:job_id>.pdf")
    def support_pdf(job_id):
        """A job sheet to print or keep, once someone has got the job."""
        job = support_store.job(job_id)
        if job is None:
            abort(404)
        if job["status"] == "open":
            abort(409, "A job sheet is ready once someone presses Get job.")
        try:
            data = converters.job_sheet_pdf(*support_sheet(job))
        except converters.ConversionError as pdf_error:
            abort(500, str(pdf_error))
        response = send_file(io.BytesIO(data), mimetype="application/pdf", as_attachment=True,
                             download_name=f"it-support-job-{job_id}.pdf")
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.post("/support/<int:job_id>/google-doc")
    def support_google_doc(job_id):
        """Request #43: the job sheet as a Google Doc anyone with the link can view, its link kept on the job."""
        job = support_job_or_flash(job_id)
        if job is None:
            return support_back()
        if job["status"] == "open":
            abort(409, "A job sheet is ready once someone presses Get job.")
        title, rows, sections, image = support_sheet(job)
        ticket = support_ticket(job["id"])
        # Request #55: a compact report, and Update puts the job into the same Doc so its link stays the same.
        html = converters.job_sheet_html(
            job["title"], rows, sections, image, heading=f"IT SUPPORT · JOB REPORT · {ticket}",
            footer=f"Made by Network Files on {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC by {g.user['username']}")
        updating = bool(google_docs.doc_id(job["google_doc"]))
        try:
            link = google_docs.create_doc(chat.setting, f"{ticket} {title}", html,
                                          file_id=google_docs.doc_id(job["google_doc"]))
        except google_docs.GoogleDocsError as error:
            flash(f"Could not {'update' if updating else 'make'} the Google Doc. {error}", "error")
            return support_back(job_id)
        support_store.set_google_doc(job_id, link)
        support_sheet_later()
        activity_log.add(g.user["id"], "support", "updated the Google Doc" if updating else "made a Google Doc",
                         job["title"])
        flash("The Google Doc is up to date; its link is the same." if updating
              else "The Google Doc is ready. Press Copy link to share it.", "success")
        return support_back(job_id)

    # Request #46: one Google Sheet lists every job (to do first) with its times, status and Google Doc link.
    # It keeps the same link: pressing Update, and every change to a job, puts the list in it again.
    support_sheet_lock = threading.Lock()

    def support_sheet_rows():
        rows = [["Ticket", "Problem", "Status", "How urgent", "Kind of problem", "Where", "Asked by",
                 "Asked at (UTC)", "Working on it / done by", "Last change (UTC)", "Google Doc"]]
        for job in support_store.all():
            rows.append([
                support_ticket(job["id"]), job["title"], SUPPORT_STATUSES.get(job["status"], job["status"]),
                SUPPORT_PRIORITIES.get(job["priority"], job["priority"]),
                SUPPORT_CATEGORIES.get(job["category"], job["category"]), job["place"],
                job["requester"] or "a deleted account", job["created_at"][:16],
                (job["helper"] or "") if job["status"] != "open" else "", job["updated_at"][:16],
                job["google_doc"] if job["status"] != "open" else "",
            ])
        return rows

    def sync_support_sheet():
        """Put the job list in the Google Sheet (making it the first time); its link."""
        with support_sheet_lock:
            highlights = {
                2: {SUPPORT_STATUSES[key]: color for key, color in SUPPORT_SHEET_STATUS_COLORS.items()},
                3: {SUPPORT_PRIORITIES[key]: color for key, color in SUPPORT_SHEET_PRIORITY_COLORS.items()},
            }
            file_id, link = google_docs.save_sheet(chat.setting, SUPPORT_SHEET_NAME, support_sheet_rows(),
                                                   chat.setting("SUPPORT_SHEET_ID"), highlights)
            settings_store.save({"SUPPORT_SHEET_ID": file_id, "SUPPORT_SHEET_LINK": link})
        return link

    def support_sheet_later():
        """After a job changes, bring the Google Sheet up to date in the background, once there is one."""
        if not chat.setting("SUPPORT_SHEET_ID") or not google_docs.configured(chat.setting):
            return

        def run():
            try:
                sync_support_sheet()
            except google_docs.GoogleDocsError as error:
                app.logger.warning("Could not update the IT support Google Sheet: %s", error)
            except Exception:
                app.logger.exception("Could not update the IT support Google Sheet")

        thread = threading.Thread(target=run, name="support-sheet", daemon=True)
        app.extensions["support_sheet_thread"] = thread  # Tests wait for it.
        thread.start()

    @app.post("/support/google-sheet")
    def support_google_sheet():
        """Make or update the Google Sheet of jobs now, and show its link to copy."""
        try:
            sync_support_sheet()
        except google_docs.GoogleDocsError as error:
            flash(f"Could not update the Google Sheet. {error}", "error")
            return support_back()
        activity_log.add(g.user["id"], "support", "updated the Google Sheet", SUPPORT_SHEET_NAME)
        flash("The Google Sheet of jobs is up to date. Press Copy link to share it.", "success")
        return support_back()

    @app.post("/support/<int:job_id>/take")
    def support_take(job_id):
        """Get the job: the person who presses it is now working on it."""
        job = support_job_or_flash(job_id)
        if job is None:
            pass
        elif not support_store.take(job_id, g.user["id"]):
            job = support_store.job(job_id) or job  # Someone may have got it a moment ago.
            flash(f"{job['helper'] or 'Someone'} is already working on that job." if job["status"] == "in_progress"
                  else "That job is already done.", "error")
        else:
            notification_store.add([job["requested_by"]], g.user["id"], "support",
                                   f"{g.user['username']} is working on your IT support job “{job['title']}”",
                                   url_for("support", show="mine", _anchor=f"job-{job_id}"))
            activity_log.add(g.user["id"], "support", "took a job", job["title"])
            support_sheet_later()
            flash(f"You got the job “{job['title']}”. Press Mark as done when it's fixed.", "success")
        return support_back(job_id)

    @app.post("/support/<int:job_id>/release")
    def support_release(job_id):
        """Hand a job back so someone else can take it."""
        job = support_job_or_flash(job_id)
        if job is not None:
            if job["status"] != "in_progress" or (job["assigned_to"] != g.user["id"] and not g.user["is_admin"]):
                abort(403, "Only the person working on a job, or an administrator, can hand it back.")
            support_store.set_status(job_id, "open", None, "")
            support_sheet_later()
            flash(f"“{job['title']}” is waiting for someone to take it again.", "success")
        return support_back(job_id)

    @app.post("/support/<int:job_id>/done")
    def support_done(job_id):
        job = support_job_or_flash(job_id)
        note = request.form.get("resolution", "").strip().replace("\r\n", "\n")[:1000]
        if job is not None:
            if job["status"] == "done":
                flash("That job is already done.", "error")
                return support_back(job_id)
            # Whoever took it finishes it; an administrator can close any job, even one nobody took.
            if job["assigned_to"] != g.user["id"] and not g.user["is_admin"]:
                abort(403, "Only the person working on a job, or an administrator, can mark it as done.")
            support_store.set_status(job_id, "done", job["assigned_to"] or g.user["id"], note)
            notification_store.add([job["requested_by"]], g.user["id"], "support",
                                   f"{g.user['username']} finished your IT support job “{job['title']}”"
                                   + (f": {note}" if note else ""),
                                   url_for("support", show="mine", _anchor=f"job-{job_id}"))
            activity_log.add(g.user["id"], "support", "finished a job", job["title"])
            support_sheet_later()
            flash(f"“{job['title']}” is done. {job['requester'] or 'The person who asked'} has been told.", "success")
        return support_back(job_id)

    @app.post("/support/<int:job_id>/reopen")
    def support_reopen(job_id):
        """Still broken: the person who asked (or an administrator) sends a finished job back."""
        job = support_job_or_flash(job_id)
        if job is not None:
            if job["requested_by"] != g.user["id"] and not g.user["is_admin"]:
                abort(403, "Only the person who asked for help, or an administrator, can reopen a job.")
            if job["status"] != "done":
                flash("That job isn't done yet.", "error")
            else:
                helper = job["assigned_to"]
                support_store.set_status(job_id, "in_progress" if helper else "open", helper, "")
                support_sheet_later()
                notification_store.add([helper] if helper else user_store.admin_ids(), g.user["id"], "support",
                                       f"{g.user['username']} reopened the IT support job “{job['title']}”",
                                       url_for("support", _anchor=f"job-{job_id}"))
                flash(f"“{job['title']}” is open again.", "success")
        return support_back(job_id)

    @app.post("/support/<int:job_id>/delete")
    def support_delete(job_id):
        job = support_store.job(job_id)
        if job is not None:
            if not g.user["is_admin"] and (job["requested_by"] != g.user["id"] or job["status"] != "open"):
                abort(403, "You can only remove your own job before someone takes it.")
            support_store.delete(job_id)
            remove_mission_image(job["image"])
            support_sheet_later()
            flash("Job removed.", "success")
        return support_back()

    # ----------------------------------------------------------------- quests

    def quest_day():
        """Today's date and when it began in UTC (as stored), in the quests' time zone."""
        offset = timedelta(hours=QUEST_UTC_OFFSET)
        local_now = datetime.now(timezone.utc) + offset
        start = datetime(local_now.year, local_now.month, local_now.day) - offset
        return local_now.strftime("%Y-%m-%d"), start.strftime("%Y-%m-%d %H:%M:%S")

    def quest_progress(quest, user_id, since):
        area, action, _label = QUEST_ACTIONS[quest["action"]]
        return min(activity_log.count(user_id, area, action, since), quest["target"])

    def quest_context(user):
        day, since = quest_day()
        claims = quest_store.claims_on(user["id"], day)
        quests = []
        for quest in quest_store.all(active_only=not user["is_admin"]):
            if quest["action"] not in QUEST_ACTIONS:
                continue
            done = quest_progress(quest, user["id"], since) if quest["is_active"] else 0
            quests.append({**quest, "label": QUEST_ACTIONS[quest["action"]][2], "done": done,
                           "claim": claims.get(quest["id"])})
        return {"quests": quests, "quest_day": day, "quest_actions": QUEST_ACTIONS, "quest_statuses": QUEST_STATUSES,
                "quest_claims": quest_store.pending() if user["is_admin"] else [],
                "quest_form": session.pop("quest_form", None)}

    @app.post("/quests")
    def create_quest():
        admin_required()
        action = request.form.get("action", "")
        title = " ".join(request.form.get("title", "").split())
        target = wallet_amount(request.form.get("target", "1"))
        reward = wallet_amount(request.form.get("reward", ""), allow_zero=True)
        error = None
        if action not in QUEST_ACTIONS:
            error = "Choose what people need to do."
        elif target is None or target > 100:
            error = "Times a day is a whole number from 1 to 100."
        elif reward is None:
            error = f"The reward is a whole number of points from 0 to {WALLET_MAX:,}."
        elif len(title) > 120:
            error = "Keep the title under 120 characters."
        if error:
            flash(error, "error")
            session["quest_form"] = {key: request.form.get(key, "")[:120] for key in ("action", "title", "target", "reward")}
            return redirect(url_for("missions", _anchor="quests"), code=303)
        label = QUEST_ACTIONS[action][2]
        title = title or (label if target == 1 else f"{label} {target} times")
        quest_store.add(title, action, target, reward, bool(request.form.get("needs_approval")), g.user["id"])
        everyone = [person["id"] for person in user_store.all() if person["is_active"]]
        notification_store.add(everyone, g.user["id"], "mission", f"New daily quest: “{title}”",
                               url_for("missions", _anchor="quests"))
        flash(f"Daily quest added: {title}.", "success")
        return redirect(url_for("missions", _anchor="quests"), code=303)

    @app.post("/quests/<int:quest_id>/active")
    def quest_active(quest_id):
        admin_required()
        quest = quest_store.quest(quest_id)
        if quest is not None:
            is_active = request.form.get("active") == "1"
            quest_store.set_active(quest_id, is_active)
            flash(f"“{quest['title']}” is {'on' if is_active else 'off: people no longer see it'}.", "success")
        return redirect(url_for("missions", _anchor="quests"), code=303)

    @app.post("/quests/<int:quest_id>/delete")
    def quest_delete(quest_id):
        admin_required()
        if quest_store.quest(quest_id) is not None:
            quest_store.delete(quest_id)
            flash("Daily quest deleted.", "success")
        return redirect(url_for("missions", _anchor="quests"), code=303)

    @app.post("/quests/<int:quest_id>/claim")
    def quest_claim(quest_id):
        quest = quest_store.quest(quest_id)
        day, since = quest_day()
        error = None
        if quest is None or not quest["is_active"] or quest["action"] not in QUEST_ACTIONS:
            error = "That quest isn't available."
        elif quest_store.claims_on(g.user["id"], day).get(quest_id):
            error = "You've already claimed this quest today. It starts again tomorrow."
        elif quest_progress(quest, g.user["id"], since) < quest["target"]:
            error = "Finish the quest first."
        if error:
            flash(error, "error")
            return redirect(url_for("missions", _anchor="quests"), code=303)
        try:
            quest_store.add_claim(quest_id, g.user["id"], day, "pending" if quest["needs_approval"] else "approved")
        except Exception:  # The unique index stops a double claim sent at the same moment.
            flash("You've already claimed this quest today.", "error")
            return redirect(url_for("missions", _anchor="quests"), code=303)
        if quest["needs_approval"]:
            notification_store.add(user_store.admin_ids(), g.user["id"], "mission",
                                   f"{g.user['username']} finished the daily quest “{quest['title']}”",
                                   url_for("missions", _anchor="quest-claims"))
            flash("Claimed! An administrator will approve it, then the points go to your wallet.", "success")
        else:
            if quest["reward"]:
                wallet_store.reward(g.user["id"], quest["reward"], f"Daily quest: {quest['title']} ({day})"[:WALLET_NOTE], None)
            flash(f"Quest complete!" + (f" {quest['reward']:,} points went to your wallet." if quest["reward"] else ""),
                  "success")
        return redirect(url_for("missions", _anchor="quests"), code=303)

    @app.post("/quests/claims/<int:claim_id>/review")
    def quest_review(claim_id):
        admin_required()
        claim = quest_store.claim(claim_id)
        decision = request.form.get("decision", "")
        note = mission_text("note", 1000)[:1000]
        if claim is None or claim["status"] != "pending":
            flash("That claim was already decided or no longer exists.", "error")
        elif decision not in ("approved", "declined"):
            flash("Choose Approve or Decline.", "error")
        elif decision == "declined" and not note:
            flash("Say why when declining a claim.", "error")
        elif quest_store.review(claim_id, decision, note, g.user["id"]):
            paid = decision == "approved" and claim["reward"] > 0
            if paid:
                wallet_store.reward(claim["user_id"], claim["reward"],
                                    f"Daily quest: {claim['quest_title']} ({claim['day']})"[:WALLET_NOTE], g.user["id"])
            notification_store.add([claim["user_id"]], g.user["id"], "mission",
                                   f"{g.user['username']} {'approved' if decision == 'approved' else 'declined'} your "
                                   f"daily quest “{claim['quest_title']}”"
                                   + (f" and {claim['reward']:,} points went to your wallet" if paid else "")
                                   + (f": {note}" if note else ""),
                                   url_for("missions", _anchor="quests"))
            flash(f"{claim['author']}'s quest {'approved' if decision == 'approved' else 'declined'}"
                  + (f", and {claim['reward']:,} points went to their wallet." if paid else "."), "success")
        return redirect(url_for("missions", _anchor="quest-claims"), code=303)

    # ------------------------------------------------------------------ games

    def game_side(game, user):
        """"w" or "b" if this person plays in the game, else None (they're watching)."""
        if game and user:
            if game["white_id"] == user["id"]:
                return "w"
            if game["black_id"] == user["id"]:
                return "b"
        return None

    def game_names(game):
        computer = f"Computer ({checkers.LEVELS.get(game['level'], game['level'])})"
        return {"w": game["white"] or "?", "b": computer if game["mode"] == "bot" else (game["black"] or "")}

    def game_result_text(game):
        names = game_names(game)
        if game["status"] == "cancelled":
            return "Room closed: nobody joined in time" if game["ending"] == "expired" else "Cancelled"
        if game["winner"] == "draw":
            return "Draw: 40 king moves in a row without a capture"
        if game["winner"] in ("w", "b"):
            how = {"resigned": f"{names[checkers.other(game['winner'])]} resigned",
                   "timeout": f"{names[checkers.other(game['winner'])]} ran out of time",
                   "captured_all": "every piece captured",
                   "blocked": "no legal move left"}.get(game["ending"], "")
            return f"{names[game['winner']]} won" + (f" ({how})" if how else "")
        return ""

    def game_payload(game, user):
        state = game["state"]
        left = game_seconds_left(game)
        side = game_side(game, user)
        my_turn = game["status"] == "playing" and side == state["turn"]
        moves = checkers.legal_moves(state["board"], state["turn"]) if my_turn else []
        return {
            "id": game["id"], "mode": game["mode"], "status": game["status"], "version": game["version"],
            "board": state["board"], "turn": state["turn"], "last": state.get("last"), "you": side,
            "players": game_names(game), "bet": game["bet"], "counts": checkers.counts(state["board"]),
            "winner": game["winner"], "result": game_result_text(game),
            "moves": [move["path"] for move in moves], "must_capture": bool(moves and moves[0]["captured"]),
            "plies": state.get("plies", 0), "room_minutes": game["room_minutes"], "move_seconds": game["move_seconds"],
            "seconds_left": None if left is None else math.ceil(left),
        }

    def game_seconds_left(game):
        """Seconds before a waiting room closes or the player to move runs out of time; None without a limit.
        A player's time starts when the game last changed: the join or the other player's move."""
        if game["status"] == "waiting" and game["room_minutes"]:
            start, limit = game["created_at"], game["room_minutes"] * 60
        elif game["status"] == "playing" and game["mode"] == "pvp" and game["move_seconds"]:
            start, limit = game["updated_at"], game["move_seconds"]
        else:
            return None
        return max(0.0, limit - (datetime.now(timezone.utc) - parse_note_time(start)).total_seconds())

    def check_game_clock(game):
        """Closes a room nobody joined in time, or ends a game whose player to move ran out of time.
        Clocks are checked whenever a game is looked at. Returns the game as it is now."""
        if game is None or game_seconds_left(game) != 0:
            return game
        if game["status"] == "waiting":
            if game_store.update(game, status="cancelled", ending="expired"):
                with app.test_request_context():
                    link = url_for("games_page")
                notification_store.add([game["white_id"]], None, "game",
                                       "Your Thai checkers room closed: nobody joined in time.", link)
        else:
            winner = checkers.other(game["state"]["turn"])
            if game_store.update(game, status="finished", winner=winner, ending="timeout"):
                finish_game(game, winner, "timeout")
        return game_store.get(game["id"])

    def current_game(game_id):
        return check_game_clock(game_store.get(game_id))

    def finish_game(game, winner, ending):
        """After a game has been saved as finished: pay out the bet, log it and tell the players."""
        names = game_names(game)
        note = f"Thai checkers #{game['id']}"
        if game["mode"] == "pvp" and game["bet"]:
            if winner in ("w", "b"):
                winner_id = game["white_id"] if winner == "w" else game["black_id"]
                loser_id = game["black_id"] if winner == "w" else game["white_id"]
                wallet_store.pay_out([(winner_id, 2 * game["bet"], "bet_win", loser_id)], note)
            else:
                wallet_store.pay_out([(game["white_id"], game["bet"], "bet_refund", game["black_id"]),
                                      (game["black_id"], game["bet"], "bet_refund", game["white_id"])], note)
        finished = {**game, "status": "finished", "winner": winner, "ending": ending}
        text = game_result_text(finished)
        players = [uid for uid in (game["white_id"], game["black_id"]) if uid]
        for uid in players:
            activity_log.add(uid, "games", "finished a game", f"#{game['id']}: {text}")
        if game["mode"] == "pvp":
            with app.test_request_context():
                link = url_for("game_page", game_id=game["id"])
            for uid in players:
                notification_store.add([uid], None, "game", f"Thai checkers: {text}"
                                       + (f" · bet {game['bet']:,} points" if game["bet"] else ""), link)

    def ending_for(state, winner):
        if winner == "draw":
            return "draw_moves"
        return "captured_all" if checkers.counts(state["board"])[checkers.other(winner)] == 0 else "blocked"

    def game_error(message, status=409):
        return jsonify(error=message), status

    @app.get("/games")
    def games_page():
        user = g.user
        for game in game_store.waiting() + game_store.live():
            check_game_clock(game)
        mine = [game for game in game_store.live() if game_side(game, user)]
        return render_template(
            "games.html", rooms=game_store.waiting(), live=[game for game in game_store.live() if not game_side(game, user)],
            mine=mine, recent=game_store.recent(user["id"]), levels=checkers.LEVELS, names=game_names,
            result_text=game_result_text, balance=wallet_store.balance(user["id"]), max_bet=WALLET_MAX,
            room_times=GAME_ROOM_MINUTES, move_times=GAME_MOVE_SECONDS, room_default=GAME_ROOM_DEFAULT,
            move_default=GAME_MOVE_DEFAULT, seconds_left=game_seconds_left,
        )

    @app.post("/games/bot")
    def game_against_computer():
        level = request.form.get("level", "medium")
        if level not in checkers.LEVELS:
            level = "medium"
        game_id = game_store.create("bot", g.user["id"], level=level)
        return redirect(url_for("game_page", game_id=game_id), code=303)

    @app.post("/games/room")
    def game_room():
        bet = wallet_amount(request.form.get("bet", ""), allow_zero=True)
        room_minutes = request.form.get("room_minutes", GAME_ROOM_DEFAULT, type=int)
        move_seconds = request.form.get("move_seconds", GAME_MOVE_DEFAULT, type=int)
        error = None
        if room_minutes not in GAME_ROOM_MINUTES:
            error = "Choose how long the room stays open."
        elif move_seconds not in GAME_MOVE_SECONDS:
            error = "Choose the time for each move."
        elif bet is None:
            error = f"The bet is a whole number of points from 0 to {WALLET_MAX:,}."
        elif bet and wallet_store.balance(g.user["id"]) < bet:
            error = "You don't have enough points for that bet."
        elif any(check_game_clock(game)["status"] == "waiting" for game in game_store.waiting()
                 if game["white_id"] == g.user["id"]):
            error = "You already have a room waiting for a player."
        if error:
            flash(error, "error")
            return redirect(url_for("games_page"), code=303)
        game_id = game_store.create("pvp", g.user["id"], bet=bet, room_minutes=room_minutes, move_seconds=move_seconds)
        flash(f"Room created. The game starts when someone joins; the room closes after {GAME_ROOM_MINUTES[room_minutes]}"
              " if nobody does." + (f" Each player bets {bet:,} points." if bet else ""), "success")
        return redirect(url_for("game_page", game_id=game_id), code=303)

    @app.post("/games/<int:game_id>/join")
    def game_join(game_id):
        game = current_game(game_id)
        if game is None or game["status"] != "waiting":
            flash("That room isn't waiting for a player any more.", "error")
            return redirect(url_for("games_page"), code=303)
        if game["white_id"] == g.user["id"]:
            flash("This is your own room. Wait for someone to join.", "error")
            return redirect(url_for("game_page", game_id=game_id), code=303)
        note = f"Thai checkers #{game_id}"
        if game["bet"]:
            try:
                wallet_store.stake([game["white_id"], g.user["id"]], game["bet"], note)
            except ValueError as error:
                short = "You don't" if error.args[0] == g.user["id"] else f"{game['white']} doesn't"
                flash(f"{short} have enough points for the {game['bet']:,}-point bet.", "error")
                return redirect(url_for("games_page"), code=303)
        if not game_store.update(game, black_id=g.user["id"], status="playing"):
            if game["bet"]:  # Someone else joined first: give the bets back.
                wallet_store.pay_out([(game["white_id"], game["bet"], "bet_refund", g.user["id"]),
                                      (g.user["id"], game["bet"], "bet_refund", game["white_id"])], note)
            flash("Someone else joined that room first.", "error")
            return redirect(url_for("games_page"), code=303)
        notification_store.add([game["white_id"]], g.user["id"], "game",
                               f"{g.user['username']} joined your Thai checkers room. Your move!",
                               url_for("game_page", game_id=game_id))
        return redirect(url_for("game_page", game_id=game_id), code=303)

    @app.post("/games/<int:game_id>/cancel")
    def game_cancel(game_id):
        game = current_game(game_id)
        if game and game["status"] == "waiting" and (game["white_id"] == g.user["id"] or g.user["is_admin"]):
            game_store.update(game, status="cancelled")
            flash("Room cancelled.", "success")
        return redirect(url_for("games_page"), code=303)

    @app.get("/games/<int:game_id>")
    def game_page(game_id):
        game = current_game(game_id)
        if game is None:
            abort(404)
        return render_template("game.html", game=game, payload=game_payload(game, g.user), poll_ms=GAME_POLL_MS,
                               levels=checkers.LEVELS, statuses=GAME_STATUSES, room_times=GAME_ROOM_MINUTES,
                               move_times=GAME_MOVE_SECONDS)

    @app.get("/games/<int:game_id>/state")
    def game_state(game_id):
        game = current_game(game_id)
        if game is None:
            abort(404)
        return jsonify(game_payload(game, g.user))

    @app.post("/games/<int:game_id>/move")
    def game_move(game_id):
        game = current_game(game_id)
        data = request.get_json(silent=True) or {}
        side = game_side(game, g.user)
        if game is None:
            abort(404)
        if game["status"] != "playing":
            return game_error("Time ran out for that move." if game["ending"] == "timeout" else "This game isn't being played.")
        if side is None:
            return game_error("You're watching this game.", 403)
        if game["state"]["turn"] != side or data.get("version") != game["version"]:
            return game_error("The board has changed. It has been brought up to date.")
        path = data.get("path")
        if not isinstance(path, list) or not all(isinstance(square, int) for square in path):
            return game_error("Choose a move on the board.", 400)
        try:
            state, winner = checkers.play(game["state"], path)
        except ValueError as error:
            return game_error(str(error), 400)
        changes = {"state": state}
        if winner:
            changes.update(status="finished", winner=winner, ending=ending_for(state, winner))
        if not game_store.update(game, **changes):
            return game_error("The board has changed. It has been brought up to date.")
        if winner:
            finish_game(game, winner, changes["ending"])
        elif game["mode"] == "bot":
            game = current_game(game_id)
            reply = checkers.choose_move(state, game["level"])
            state, winner = checkers.play(state, reply["path"])
            changes = {"state": state}
            if winner:
                changes.update(status="finished", winner=winner, ending=ending_for(state, winner))
            if game_store.update(game, **changes) and winner:
                finish_game(game, winner, changes["ending"])
        return jsonify(game_payload(game_store.get(game_id), g.user))

    @app.post("/games/<int:game_id>/resign")
    def game_resign(game_id):
        game = current_game(game_id)
        side = game_side(game, g.user)
        if game is None:
            abort(404)
        if game["status"] != "playing" or side is None:
            return game_error("You can only resign from a game you're playing.")
        winner = checkers.other(side)
        if not game_store.update(game, status="finished", winner=winner, ending="resigned"):
            return game_error("The board has changed. Try again.")
        finish_game(game, winner, "resigned")
        return jsonify(game_payload(game_store.get(game_id), g.user))

    # ----------------------------------------------------------------- wallet

    def wallet_amount(value, allow_zero=False):
        """A whole number of points from the form ("1,500" is fine), or None if it isn't one."""
        value = value.strip().replace(",", "")
        if allow_zero and not value:
            return 0
        if not value.isdigit():
            return None
        amount = int(value)
        return amount if (0 if allow_zero else 1) <= amount <= WALLET_MAX else None

    @app.get("/wallet")
    def wallet():
        user = g.user
        people = [person for person in user_store.all() if person["is_active"]]
        balances = wallet_store.balances() if user["is_admin"] else {}
        history = wallet_store.history(user["id"])
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        this_month = [entry for entry in history if entry["created_at"].startswith(month)]
        return render_template(
            "wallet.html", balance=wallet_store.balance(user["id"]), history=history,
            month_in=sum(entry["amount"] for entry in this_month if entry["amount"] > 0),
            month_out=-sum(entry["amount"] for entry in this_month if entry["amount"] < 0),
            everyone=wallet_store.history() if user["is_admin"] else [],
            recipients=[person for person in people if person["id"] != user["id"]],
            people=[{**person, "balance": balances.get(person["id"], 0)} for person in people],
            offers=wallet_store.offers(active_only=not user["is_admin"]),
            economy=wallet_store.economy(), kinds=WALLET_KINDS, max_amount=WALLET_MAX,
        )

    @app.post("/wallet/transfer")
    def wallet_transfer():
        recipient = user_store.by_name(request.form.get("to", "").strip())
        amount = wallet_amount(request.form.get("amount", ""))
        note = " ".join(request.form.get("note", "").split())[:WALLET_NOTE]
        error = None
        if recipient is None or not recipient["is_active"]:
            error = "Choose who to send points to."
        elif recipient["id"] == g.user["id"]:
            error = "You can't send points to yourself."
        elif amount is None:
            error = f"Send a whole number of points from 1 to {WALLET_MAX:,}."
        else:
            try:
                wallet_store.transfer(g.user["id"], recipient["id"], amount, note)
            except ValueError as exc:
                error = str(exc)
        if error:
            flash(error, "error")
        else:
            notification_store.add([recipient["id"]], g.user["id"], "wallet",
                                   f"{g.user['username']} sent you {amount:,} points" + (f": {note}" if note else ""),
                                   url_for("wallet"))
            flash(f"Sent {amount:,} points to {recipient['username']}.", "success")
        return redirect(url_for("wallet"), code=303)

    @app.post("/wallet/deposit")
    def wallet_deposit():
        admin_required()
        person = user_store.get(request.form.get("user_id", type=int) or 0)
        amount = wallet_amount(request.form.get("amount", ""))
        take = request.form.get("action") == "take"
        note = " ".join(request.form.get("note", "").split())[:WALLET_NOTE]
        error = None
        if person is None:
            error = "Choose whose wallet to change."
        elif amount is None:
            error = f"Enter a whole number of points from 1 to {WALLET_MAX:,}."
        else:
            try:
                wallet_store.deposit(person["id"], -amount if take else amount, note, g.user["id"])
            except ValueError as exc:
                error = str(exc)
        if error:
            flash(error, "error")
        else:
            if not take:
                notification_store.add([person["id"]], g.user["id"], "wallet",
                                       f"{g.user['username']} deposited {amount:,} points in your wallet"
                                       + (f": {note}" if note else ""), url_for("wallet"))
            flash(f"{'Took' if take else 'Deposited'} {amount:,} points {'from' if take else 'for'} "
                  f"{person['username']}.", "success")
        return redirect(url_for("wallet", _anchor="deposit"), code=303)

    def exchange_back():
        """Rewards are shown on both Wallet → Exchange and Missions → Reward goals; go back to where it came from."""
        if request.form.get("back") == "missions":
            return redirect(url_for("missions", _anchor="goals"), code=303)
        return redirect(url_for("wallet", _anchor="exchange"), code=303)

    @app.post("/wallet/offers")
    def wallet_offer_create():
        admin_required()
        title = " ".join(request.form.get("title", "").split())
        details = mission_text("details", WALLET_NOTE * 5)
        price = wallet_amount(request.form.get("price", ""))
        stock = request.form.get("stock", "").strip()
        stock = -1 if not stock else wallet_amount(stock)
        error = None
        if not title or len(title) > 120:
            error = "Give the offer a name under 120 characters."
        elif len(details) > WALLET_NOTE * 5:
            error = f"Keep the details under {WALLET_NOTE * 5:,} characters."
        elif price is None:
            error = f"The price is a whole number of points from 1 to {WALLET_MAX:,}."
        elif stock is None:
            error = "How many are available is a whole number, or leave it empty for no limit."
        image = ""
        upload = request.files.get("image")
        if not error and upload and upload.filename:
            try:
                image = save_mission_image(upload)
            except ValueError as image_error:
                error = str(image_error)
        if error:
            flash(error, "error")
        else:
            wallet_store.add_offer(title, price, stock, g.user["id"], details, image)
            flash(f"Offer added: {title} for {price:,} points.", "success")
        return exchange_back()

    @app.post("/wallet/offers/<int:offer_id>/active")
    def wallet_offer_active(offer_id):
        admin_required()
        offer = wallet_store.offer(offer_id)
        if offer is not None:
            is_active = request.form.get("active") == "1"
            wallet_store.set_offer_active(offer_id, is_active)
            flash(f"“{offer['title']}” is {'on' if is_active else 'off: people no longer see it'}.", "success")
        return exchange_back()

    @app.post("/wallet/offers/<int:offer_id>/delete")
    def wallet_offer_delete(offer_id):
        admin_required()
        offer = wallet_store.offer(offer_id)
        if offer is not None:
            wallet_store.delete_offer(offer_id)
            remove_mission_image(offer["image"])
            flash("Offer deleted.", "success")
        return exchange_back()

    @app.post("/wallet/offers/<int:offer_id>/image")
    def wallet_offer_image(offer_id):
        admin_required()
        offer = wallet_store.offer(offer_id)
        upload = request.files.get("image")
        if offer is None:
            flash("That reward no longer exists.", "error")
        elif request.form.get("remove"):
            wallet_store.set_offer_image(offer_id, "")
            remove_mission_image(offer["image"])
            flash("Picture removed.", "success")
        elif upload and upload.filename:
            try:
                name = save_mission_image(upload)
            except ValueError as error:
                flash(str(error), "error")
            else:
                wallet_store.set_offer_image(offer_id, name)
                remove_mission_image(offer["image"])
                flash(f"New picture for “{offer['title']}”.", "success")
        else:
            flash("Choose a picture first.", "error")
        return exchange_back()

    @app.post("/wallet/offers/<int:offer_id>/exchange")
    def wallet_exchange(offer_id):
        try:
            offer = wallet_store.exchange(g.user["id"], offer_id)
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            notification_store.add(user_store.admin_ids(), g.user["id"], "wallet",
                                   f"{g.user['username']} exchanged {offer['price']:,} points for “{offer['title']}”",
                                   url_for("wallet", _anchor="wallet-all"))
            flash(f"Exchanged {offer['price']:,} points for {offer['title']}. An administrator will hand it over.",
                  "success")
        return exchange_back()

    # ------------------------------------------------------------------- feed

    @app.template_filter("feed_text")
    def feed_text(value):
        """Post and comment text: escaped, with links and @mentions made clickable."""
        def linked(match):
            if match.group("link"):
                return f'<a href="{match.group("link")}" target="_blank" rel="noopener noreferrer">{match.group("link")}</a>'
            return f'<span class="feed-mention">@{match.group("name")}</span>'

        return Markup(FEED_TOKENS.sub(linked, str(escape(value))))

    def mentioned_ids(text):
        names = {name.lower() for name in MENTION.findall(text)}
        users = (user_store.by_name(name) for name in names)
        return [user["id"] for user in users if user and user["is_active"]]

    def snippet(text, size=60):
        text = " ".join(text.split())
        return text if len(text) <= size else text[: size - 1] + "…"

    def save_feed_upload(upload):
        """Check one photo or video and save it; return (kind, stored name, mime) or raise ValueError."""
        name = download_stem(upload.filename) + Path(upload.filename).suffix.lower()
        extension = Path(upload.filename).suffix.lower()
        if extension in FEED_IMAGES:
            kind, limit = "image", FEED_MAX_IMAGE
        elif extension in FEED_VIDEOS:
            kind, limit = "video", FEED_MAX_VIDEO
        else:
            raise ValueError(f"“{name}” is not a photo or video this page can show (JPG, PNG, GIF, WebP, HEIC, "
                             "MP4, MOV or WebM).")
        temp = tempfile.NamedTemporaryFile(dir=feed_media_dir, prefix=".upload-", delete=False)
        try:
            with temp:
                upload.save(temp)
            path = Path(temp.name)
            size = path.stat().st_size
            if size > limit:
                raise ValueError(f"“{name}” is too big: photos can be up to 25 MB and videos up to 500 MB.")
            with path.open("rb") as handle:
                head = handle.read(16)
            if kind == "image":
                from PIL import Image, UnidentifiedImageError
                if extension in (".heic", ".heif"):
                    from pillow_heif import register_heif_opener
                    register_heif_opener()
                try:
                    with Image.open(path) as image:
                        image.verify()
                    if extension in (".heic", ".heif"):
                        with Image.open(path) as image:
                            converted = path.with_suffix(".jpg")
                            image.convert("RGB").save(converted, "JPEG", quality=88)
                        path.unlink()
                        path = converted
                        extension = ".jpg"
                except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
                    raise ValueError(f"“{name}” is not a photo the server can read.")
            else:
                box = head[4:8]
                is_webm = head[:4] == b"\x1aE\xdf\xa3"
                is_mp4 = box == b"ftyp" or (extension == ".mov" and box in (b"moov", b"wide", b"mdat", b"free", b"skip"))
                if not (is_webm if extension == ".webm" else is_mp4):
                    raise ValueError(f"“{name}” is not a video the browser can play.")
            stored = f"{secrets.token_hex(16)}{extension}"
            path.rename(feed_media_dir / stored)
            return kind, stored, (FEED_IMAGES | FEED_VIDEOS)[extension]
        except BaseException:
            Path(temp.name).unlink(missing_ok=True)
            Path(temp.name).with_suffix(".jpg").unlink(missing_ok=True)
            raise

    avatar_dir = feed_media_dir / "avatars"
    avatar_dir.mkdir(exist_ok=True)
    AVATAR_NAME = re.compile(r"[0-9a-f]{32}\.jpg")

    def save_avatar(upload):
        """Crop a profile photo to a 320 px square JPEG (no location data kept); return its file name."""
        from PIL import Image, ImageOps, UnidentifiedImageError
        from pillow_heif import register_heif_opener

        register_heif_opener()
        data = upload.read(FEED_MAX_IMAGE + 1)
        if len(data) > FEED_MAX_IMAGE:
            raise ValueError("Profile photos can be up to 25 MB.")
        try:
            with Image.open(io.BytesIO(data)) as image:
                image = ImageOps.exif_transpose(image).convert("RGB")
                image = ImageOps.fit(image, (320, 320), Image.LANCZOS)
        except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
            raise ValueError("That file is not a photo the server can read. Try a JPG or PNG.")
        name = f"{secrets.token_hex(16)}.jpg"
        image.save(avatar_dir / name, "JPEG", quality=88)
        return name

    def remove_avatar(name):
        if name and AVATAR_NAME.fullmatch(name):
            (avatar_dir / name).unlink(missing_ok=True)

    @app.get("/avatars/<name>")
    def avatar_image(name):
        if not AVATAR_NAME.fullmatch(name) or not (avatar_dir / name).is_file():
            abort(404)
        # Each new photo gets a new name, so browsers can keep this one for good.
        response = send_file(avatar_dir / name, mimetype="image/jpeg", max_age=365 * 24 * 3600)
        response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return response

    mission_image_dir = feed_media_dir / "missions"
    mission_image_dir.mkdir(exist_ok=True)

    def save_mission_image(upload):
        """A mission's or reward's cover picture, at most 1600 px wide, as JPEG (no location data kept); its file name."""
        from PIL import Image, ImageOps, UnidentifiedImageError
        from pillow_heif import register_heif_opener

        register_heif_opener()
        data = upload.read(FEED_MAX_IMAGE + 1)
        if len(data) > FEED_MAX_IMAGE:
            raise ValueError("Pictures can be up to 25 MB.")
        try:
            with Image.open(io.BytesIO(data)) as image:
                image = ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((1600, 1600), Image.LANCZOS)
        except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
            raise ValueError("That file is not a picture the server can read. Try a JPG or PNG.")
        name = f"{secrets.token_hex(16)}.jpg"
        image.save(mission_image_dir / name, "JPEG", quality=86)
        return name

    def remove_mission_image(name):
        if name and AVATAR_NAME.fullmatch(name):
            (mission_image_dir / name).unlink(missing_ok=True)

    @app.get("/missions/images/<name>")
    def mission_image(name):
        if not AVATAR_NAME.fullmatch(name) or not (mission_image_dir / name).is_file():
            abort(404)
        response = send_file(mission_image_dir / name, mimetype="image/jpeg", max_age=365 * 24 * 3600)
        response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return response

    @app.post("/missions/<int:mission_id>/image")
    def mission_set_image(mission_id):
        admin_required()
        mission = mission_store.mission(mission_id)
        if mission is None:
            flash("That mission no longer exists.", "error")
            return redirect(url_for("missions"), code=303)
        upload = request.files.get("image")
        if request.form.get("remove"):
            mission_store.set_image(mission_id, "")
            remove_mission_image(mission["image"])
            flash("Picture removed.", "success")
        elif upload and upload.filename:
            try:
                name = save_mission_image(upload)
            except ValueError as error:
                flash(str(error), "error")
            else:
                mission_store.set_image(mission_id, name)
                remove_mission_image(mission["image"])
                flash(f"New picture for “{mission['title']}”.", "success")
        else:
            flash("Choose a picture first.", "error")
        return redirect(url_for("missions", _anchor=f"mission-{mission_id}"), code=303)

    @app.template_filter("hue")
    def name_hue(name):
        """A steady colour for someone's initial when they have no profile photo."""
        return sum(ord(char) * (index + 7) for index, char in enumerate(name or "?")) % 360

    def feed_people():
        counts = feed_store.post_counts()
        people = [{**user, "posts": counts.get(user["id"], 0)} for user in user_store.all() if user["is_active"]]
        return sorted(people, key=lambda person: (person["id"] != g.user["id"], -person["posts"],
                                                  person["username"].lower()))

    def feed_render(posts, **context):
        context.setdefault("single", False)
        context.setdefault("profile", None)
        context.setdefault("before", None)
        context.setdefault("older", None)
        context.setdefault("dashboard", None)
        return render_template(
            "feed.html", posts=posts, people=feed_people(), me_stats=feed_store.stats(g.user["id"]),
            max_files=FEED_MAX_FILES, accept=",".join([*FEED_IMAGES, *FEED_VIDEOS]),
            form=session.pop("feed_form", None), **context,
        )

    def feed_dashboard(user):
        """The top of the home page: your wallet, and the missions and daily quests you can do."""
        balance = wallet_store.balance(user["id"])
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        this_month = [entry for entry in wallet_store.history(user["id"]) if entry["created_at"].startswith(month)]
        goal = wallet_store.offer(wallet_store.goal(user["id"]) or 0)
        today, since = quest_day()
        open_missions = []
        for mission in mission_store.all():
            if mission["approval"] != "approved" or not mission["is_open"]:
                continue
            mission.update(mission_phase(mission, today))
            if mission["phase"] == "ended":
                continue
            mission["done"] = any(item["user_id"] == user["id"] and item["status"] in ("pending", "approved")
                                  for item in mission["submissions"])
            open_missions.append(mission)
        quests = [{**quest, "done": quest_progress(quest, user["id"], since)}
                  for quest in quest_store.all(active_only=True) if quest["action"] in QUEST_ACTIONS]
        return {
            "balance": balance,
            "month_in": sum(entry["amount"] for entry in this_month if entry["amount"] > 0),
            "month_out": -sum(entry["amount"] for entry in this_month if entry["amount"] < 0),
            "goal": {**goal, "progress": min(100, 100 * max(balance, 0) // goal["price"])}
            if goal and goal["is_active"] and goal["price"] else None,
            "missions": [m for m in open_missions if not m["done"]][:3],
            "mission_count": sum(1 for m in open_missions if not m["done"]),
            "quests": quests,
            "quests_done": sum(1 for quest in quests if quest["done"] >= quest["target"]),
        }

    def feed_back(post_id=None, single=False):
        if single and post_id:
            return redirect(url_for("feed_post", post_id=post_id), code=303)
        return redirect(url_for("feed", _anchor=f"post-{post_id}" if post_id else None), code=303)

    def can_change(owner_id):
        return g.user["id"] == owner_id or g.user["is_admin"]

    @app.get("/")
    @app.get("/feed")  # Applied first, so links to the Feed say /feed.
    def feed():
        """The home page. Old links to "/?path=…" still open that folder in Files."""
        if request.path == "/" and "path" in request.args:
            return redirect(url_for("index", path=request.args["path"]))
        before = request.args.get("before", type=int)
        posts = feed_store.posts(g.user["id"], before_id=before)
        older = posts[-1]["id"] if len(posts) == 15 else None
        if request.args.get("partial"):  # Infinite scroll asks for just the next posts.
            return render_template("_feed_posts.html", posts=posts, single=False, older=older,
                                   next_url=url_for("feed", before=older, partial=1) if older else "")
        return feed_render(posts, before=before, older=older, dashboard=None if before else feed_dashboard(g.user))

    @app.get("/feed/u/<username>")
    def feed_profile(username):
        person = user_store.by_name(username)
        if person is None or not person["is_active"]:
            flash("There's no member with that name.", "error")
            return redirect(url_for("feed"), code=303)
        before = request.args.get("before", type=int)
        posts = feed_store.posts(g.user["id"], before_id=before, user_id=person["id"], limit=30)
        older = posts[-1]["id"] if len(posts) == 30 else None
        if request.args.get("partial"):
            return render_template("_feed_posts.html", posts=posts, single=False, older=older,
                                   next_url=url_for("feed_profile", username=person["username"], before=older,
                                                    partial=1) if older else "")
        return feed_render(posts, profile={**person, **feed_store.stats(person["id"])}, before=before, older=older)

    @app.get("/feed/posts/<int:post_id>")
    def feed_post(post_id):
        posts = feed_store.posts(g.user["id"], post_id=post_id)
        if not posts:
            flash("That post was deleted.", "error")
            return redirect(url_for("feed"), code=303)
        notification_store.read_for_post(g.user["id"], post_id)
        return feed_render(posts, single=True)

    @app.post("/feed/posts/<int:post_id>/edit")
    def feed_edit(post_id):
        post = feed_store.post(post_id)
        wants_json = request.headers.get("X-Requested-With") == "fetch"
        body = request.form.get("body", "").strip().replace("\r\n", "\n")
        error = None
        if post is None:
            error = "That post was deleted."
        elif post["user_id"] != g.user["id"]:
            error = "You can only edit your own posts."
        elif len(body) > FEED_POST_LIMIT:
            error = f"Posts can be at most {FEED_POST_LIMIT:,} characters."
        elif not body and not feed_store.posts(g.user["id"], post_id=post_id)[0]["media"]:
            error = "A post without photos or videos needs some text."
        if error:
            if wants_json:
                return jsonify(error=error), 400
            flash(error, "error")
            return redirect(url_for("feed"), code=303)
        feed_store.edit_post(post_id, body)
        if wants_json:
            return jsonify(html=str(feed_text(body)) if body else "")
        flash("Post updated.", "success")
        return feed_back(post_id, request.form.get("single") == "1")

    @app.post("/feed/posts")
    def feed_create():
        wants_json = request.headers.get("X-Requested-With") == "fetch"
        body = request.form.get("body", "").strip().replace("\r\n", "\n")
        uploads = [upload for upload in request.files.getlist("media") if upload.filename]

        def fail(message):
            if wants_json:
                return jsonify(error=message), 400
            flash(message, "error")
            session["feed_form"] = {"body": body}
            return redirect(url_for("feed"), code=303)

        if not body and not uploads:
            return fail("Write something or add a photo or video.")
        if len(body) > FEED_POST_LIMIT:
            return fail(f"Posts can be at most {FEED_POST_LIMIT:,} characters.")
        if len(uploads) > FEED_MAX_FILES:
            return fail(f"Add at most {FEED_MAX_FILES} photos and videos to one post.")
        saved = []
        try:
            for upload in uploads:
                saved.append(save_feed_upload(upload))
        except ValueError as error:
            for _kind, stored, _mime in saved:
                (feed_media_dir / stored).unlink(missing_ok=True)
            return fail(str(error))
        post_id = feed_store.add_post(g.user["id"], body, saved)
        activity_log.add(g.user["id"], "feed", "posted", body or f"{len(saved)} photo or video file(s)")
        link = url_for("feed_post", post_id=post_id)
        name = g.user["username"]
        mentioned = mentioned_ids(body)
        what = snippet(body) if body else ("shared a video" if any(k == "video" for k, _s, _m in saved)
                                          else "shared a photo")
        notification_store.add(mentioned, g.user["id"], "mention", f"{name} mentioned you in a post: “{what}”",
                               link, post_id)
        everyone = [user["id"] for user in user_store.all() if user["is_active"] and user["id"] not in mentioned]
        notification_store.add(everyone, g.user["id"], "post",
                               f"{name} posted: “{what}”" if body else f"{name} {what}.", link, post_id)
        if wants_json:
            return jsonify(url=url_for("feed", _anchor=f"post-{post_id}"))
        flash("Posted.", "success")
        return feed_back(post_id)

    @app.post("/feed/posts/<int:post_id>/delete")
    def feed_delete(post_id):
        post = feed_store.post(post_id)
        if post is None:
            flash("That post was already deleted.", "error")
        elif not can_change(post["user_id"]):
            abort(403, "You can only delete your own posts.")
        else:
            feed_store.delete_post(post_id)
            flash("Post deleted.", "success")
        return redirect(url_for("feed"), code=303)

    @app.post("/feed/posts/<int:post_id>/like")
    def feed_like(post_id):
        post = feed_store.post(post_id)
        wants_json = request.headers.get("X-Requested-With") == "fetch"
        if post is None:
            if wants_json:
                return jsonify(error="That post was deleted."), 404
            flash("That post was deleted.", "error")
            return redirect(url_for("feed"), code=303)
        liked = feed_store.toggle_like(post_id, g.user["id"])
        if liked:
            notification_store.add([post["user_id"]], g.user["id"], "like",
                                   f"{g.user['username']} liked your post" + (f": “{snippet(post['body'])}”"
                                                                             if post["body"] else "."),
                                   url_for("feed_post", post_id=post_id), post_id)
        if wants_json:
            likers = feed_store.posts(g.user["id"], post_id=post_id)[0]["likers"]
            return jsonify(liked=liked, count=len(likers), likers=likers)
        return feed_back(post_id, request.form.get("single") == "1")

    @app.post("/feed/posts/<int:post_id>/comments")
    def feed_comment(post_id):
        post = feed_store.post(post_id)
        body = request.form.get("body", "").strip().replace("\r\n", "\n")
        single = request.form.get("single") == "1"
        wants_json = request.headers.get("X-Requested-With") == "fetch"
        error = None
        if post is None:
            error = "That post was deleted."
        elif not body:
            error = "Write a comment first."
        elif len(body) > FEED_COMMENT_LIMIT:
            error = f"Comments can be at most {FEED_COMMENT_LIMIT:,} characters."
        if error:
            if wants_json:
                return jsonify(error=error), 400
            flash(error, "error")
            return feed_back(post_id if post else None, single and post is not None)

        comment_id = feed_store.add_comment(post_id, g.user["id"], body)
        activity_log.add(g.user["id"], "feed", "commented", body)
        name, link = g.user["username"], url_for("feed_post", post_id=post_id)
        mentioned = mentioned_ids(body)
        notification_store.add(mentioned, g.user["id"], "mention",
                               f"{name} mentioned you in a comment: “{snippet(body)}”", link, post_id)
        notification_store.add([post["user_id"]] if post["user_id"] not in mentioned else [], g.user["id"],
                               "comment", f"{name} commented on your post: “{snippet(body)}”", link, post_id)
        whose = "their" if post["user_id"] == g.user["id"] else f"{post['author']}'s"
        others = [uid for uid in feed_store.commenter_ids(post_id) if uid != post["user_id"] and uid not in mentioned]
        notification_store.add(others, g.user["id"], "comment",
                               f"{name} also commented on {whose} post: “{snippet(body)}”", link, post_id)
        if wants_json:
            comment = next(c for c in feed_store.posts(g.user["id"], post_id=post_id)[0]["comments"]
                           if c["id"] == comment_id)
            return jsonify(html=render_template("_feed_comment.html", comment=comment, post=post, single=single))
        return feed_back(post_id, single)

    @app.post("/feed/comments/<int:comment_id>/delete")
    def feed_comment_delete(comment_id):
        comment = feed_store.comment(comment_id)
        if comment is None:
            flash("That comment was already deleted.", "error")
            return redirect(url_for("feed"), code=303)
        post = feed_store.post(comment["post_id"])
        # People delete their own comments; the post's author and administrators can delete any on it.
        if not (can_change(comment["user_id"]) or (post and post["user_id"] == g.user["id"])):
            abort(403, "You can only delete your own comments.")
        feed_store.delete_comment(comment_id)
        flash("Comment deleted.", "success")
        return feed_back(comment["post_id"], request.form.get("single") == "1")

    @app.get("/feed/media/<int:media_id>")
    def feed_media(media_id):
        item = feed_store.media(media_id)
        path = feed_media_dir / item["stored"] if item else None
        if not path or not path.is_file():
            abort(404)
        # conditional=True answers Range requests, so videos can seek and stream.
        response = send_file(path, mimetype=item["mime"], conditional=True, max_age=7 * 24 * 3600)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "private, max-age=604800"
        return response

    # ---------------------------------------------------------- notifications

    @app.get("/notifications")
    def notifications():
        unread_only = request.args.get("show") == "unread"
        items = notification_store.for_user(g.user["id"], unread_only=unread_only)
        return render_template("notifications.html", items=items, unread_only=unread_only)

    @app.get("/notifications/<int:notification_id>/open")
    def notification_open(notification_id):
        item = notification_store.get(g.user["id"], notification_id)
        if item is None:
            flash("That notification is gone.", "error")
            return redirect(url_for("notifications"), code=303)
        notification_store.set_read(g.user["id"], notification_id)
        return redirect(safe_next(item["link"]) if item["link"] else url_for("notifications"))

    @app.post("/notifications/<int:notification_id>/read")
    def notification_read(notification_id):
        read = request.form.get("read", "1") == "1"
        notification_store.set_read(g.user["id"], notification_id, read)
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify(unread=notification_store.unread_count(g.user["id"]))
        return redirect(url_for("notifications", show=request.form.get("show") or None), code=303)

    @app.post("/notifications/read-all")
    def notifications_read_all():
        notification_store.read_all(g.user["id"])
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify(unread=0)
        flash("All notifications are marked as read.", "success")
        return redirect(safe_next(request.form.get("next", "")) if request.form.get("next")
                        else url_for("notifications"), code=303)

    @app.post("/notifications/clear")
    def notifications_clear():
        notification_store.clear_read(g.user["id"])
        flash("Read notifications were removed.", "success")
        return redirect(url_for("notifications"), code=303)

    @app.get("/notifications/poll")
    def notifications_poll():
        """For the bell in the top bar: the unread count and anything new since the last check."""
        after = request.args.get("after", default=0, type=int)
        fresh = notification_store.for_user(g.user["id"], unread_only=True, after_id=after, limit=5) if after else []
        return jsonify(
            unread=notification_store.unread_count(g.user["id"]),
            latest=notification_store.latest_id(g.user["id"]),
            fresh=[{"id": item["id"], "message": item["message"],
                    "url": url_for("notification_open", notification_id=item["id"])} for item in fresh],
        )

    @app.get("/notes")
    def notes():
        all_notes = load_notes(g.user["id"])
        query = request.args.get("q", "").strip()[:100]
        shown = all_notes
        if query:
            needle = query.lower()
            shown = [
                note
                for note in all_notes
                if needle in note["title"].lower() or needle in note["content"].lower()
            ]

        note_id = request.args.get("id", type=int)
        creating = request.args.get("new") == "1" or not all_notes
        selected = None
        if note_id is not None and not creating:
            selected = next((note for note in all_notes if note["id"] == note_id), None)
            if selected is None:
                abort(404)
        elif not creating and shown:
            selected = shown[0]

        return render_template(
            "notes.html",
            notes=shown,
            total=len(all_notes),
            selected=selected,
            creating=creating,
            # On phones the editor replaces the list only when a note was explicitly opened.
            explicit=note_id is not None or request.args.get("new") == "1",
            query=query,
        )

    @app.post("/notes/create")
    def create_note():
        title = " ".join(request.form.get("title", "").splitlines()).strip()
        content = request.form.get("content", "").strip()
        if not title or not content:
            flash("Enter both a title and note text.", "error")
        elif len(title) > 120 or len(content) > 10000:
            flash("Titles must be at most 120 characters and notes at most 10,000.", "error")
        else:
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql("INSERT INTO notes (title, content, user_id) VALUES (?, ?, ?)") + returning_id,
                    (title, content, g.user["id"]),
                )
                note_id = cursor.fetchone()["id"] if returning_id else cursor.lastrowid
            invalidate_notes(g.user["id"])
            activity_log.add(g.user["id"], "notes", "created", title)
            flash("Note saved.", "success")
            return redirect(url_for("notes", id=note_id))
        return redirect(url_for("notes", new=1))

    @app.post("/notes/<int:note_id>/edit")
    def edit_note(note_id):
        title = " ".join(request.form.get("title", "").splitlines()).strip()
        content = request.form.get("content", "").strip()
        if not title or not content:
            flash("Enter both a title and note text.", "error")
        elif len(title) > 120 or len(content) > 10000:
            flash("Titles must be at most 120 characters and notes at most 10,000.", "error")
        else:
            with notes_connection() as connection:
                cursor = connection.execute(
                    sql(
                        """
                        UPDATE notes
                        SET title = ?, content = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ? AND user_id = ?
                        """
                    ),
                    (title, content, note_id, g.user["id"]),
                )
            if cursor.rowcount == 0:
                abort(404)
            invalidate_notes(g.user["id"])
            activity_log.add(g.user["id"], "notes", "edited", title)
            flash("Note updated.", "success")
        return redirect(url_for("notes", id=note_id))

    @app.post("/notes/<int:note_id>/delete")
    def delete_note(note_id):
        with notes_connection() as connection:
            row = connection.execute(
                sql("SELECT title FROM notes WHERE id = ? AND user_id = ?"), (note_id, g.user["id"])
            ).fetchone()
            if row is None:
                abort(404)
            connection.execute(sql("DELETE FROM notes WHERE id = ?"), (note_id,))
        invalidate_notes(g.user["id"])
        activity_log.add(g.user["id"], "notes", "deleted", row["title"])
        flash("Note deleted.", "success")
        return redirect(url_for("notes"))

    @app.post("/notes/<int:note_id>/pin")
    def pin_note(note_id):
        # Pinning keeps the note's date, so it doesn't count as an edit.
        pinned = 1 if request.form.get("pinned") == "1" else 0
        with notes_connection() as connection:
            cursor = connection.execute(
                sql("UPDATE notes SET pinned = ? WHERE id = ? AND user_id = ?"),
                (pinned, note_id, g.user["id"]),
            )
        if cursor.rowcount == 0:
            abort(404)
        invalidate_notes(g.user["id"])
        flash("Note pinned." if pinned else "Note unpinned.", "success")
        query = request.form.get("q", "").strip()[:100]
        return redirect(url_for("notes", id=note_id, q=query or None))

    @app.post("/folder")
    def create_folder():
        current = normalized_relative(request.form.get("path", ""))
        name = request.form.get("name", "").strip()
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            flash("Enter a valid folder name.", "error")
            return redirect(url_for("index", path=current))
        parent = resolve_path(current)
        if not parent.is_dir():
            abort(404)
        folder = resolve_path((Path(current) / name).as_posix())
        try:
            folder.mkdir()
        except FileExistsError:
            flash("A file or folder with that name already exists.", "error")
        else:
            flash("Folder created.", "success")
        return redirect(url_for("index", path=current))

    def item_gone(relative):
        """The item was already deleted or renamed (a double click, Reload, or another
        device): go back to its folder and say so, instead of a bare Not Found page."""
        parent = PurePosixPath(relative).parent.as_posix() if relative else ""
        parent = "" if parent == "." else parent
        if parent and not resolve_path(parent).is_dir():
            parent = ""
        flash("That item no longer exists. It may have been deleted or renamed already.", "error")
        return redirect(url_for("index", path=parent or None), code=303)

    # Files belong to whoever uploaded them (1.59.0). Private files are only for their owner and
    # administrators; files from before then belong to no one, so anyone may change them as before.
    def file_visible(meta):
        return (meta is None or meta["visibility"] != "private" or meta["user_id"] == g.user["id"]
                or bool(g.user["is_admin"]))

    def file_manageable(meta):
        if g.user["is_admin"] or meta is None or meta["user_id"] == g.user["id"]:
            return True
        return meta["user_id"] is None and meta["visibility"] != "private"

    def file_shareable(meta):
        """Only the owner and administrators choose Private or Public."""
        return bool(g.user["is_admin"]) or (meta is not None and meta["user_id"] == g.user["id"])

    def item_locked(relative, target):
        """A message when this person may not rename or delete the item, else None."""
        if target.is_dir():
            if any(not file_manageable(meta) for meta in file_store.inside(relative)):
                return "This folder has files that belong to other people, so only an administrator can change it."
            return None
        if not file_manageable(file_store.get(relative)):
            return "Only the person who uploaded this file, or an administrator, can change it."
        return None

    def hidden_file(relative, target):
        return target.is_file() and not file_visible(file_store.get(relative))

    @app.post("/files/visibility")
    def file_visibility():
        relative = normalized_relative(request.form.get("path", ""))
        target = resolve_path(relative)
        if not relative or not target.is_file() or hidden_file(relative, target):
            return item_gone(relative)
        parent = PurePosixPath(relative).parent.as_posix()
        visibility = request.form.get("visibility", "")
        if visibility not in FILE_VISIBILITIES:
            flash("Choose Private or Public.", "error")
        elif not file_shareable(file_store.get(relative)):
            flash("Only the person who uploaded this file, or an administrator, can change who sees it.", "error")
        else:
            file_store.set_visibility(relative, visibility)
            flash(f"{target.name} is now {FILE_VISIBILITIES[visibility].lower()}.", "success")
        return redirect(url_for("index", path=parent if parent != "." else None), code=303)

    @app.post("/rename")
    def rename_item():
        source_relative = normalized_relative(request.form.get("path", ""))
        source = resolve_path(source_relative)
        if not source_relative or not source.exists() or hidden_file(source_relative, source):
            return item_gone(source_relative)
        parent_relative = (
            source.parent.relative_to(root).as_posix()
            if source.parent != root
            else ""
        )
        locked = item_locked(source_relative, source)
        if locked:
            flash(locked, "error")
            return redirect(url_for("index", path=parent_relative))

        new_name = request.form.get("name", "").strip()
        if (
            not new_name
            or new_name in (".", "..")
            or "/" in new_name
            or "\\" in new_name
            or "\x00" in new_name
        ):
            flash("Enter a valid file or folder name.", "error")
            return redirect(url_for("index", path=parent_relative))

        destination = resolve_path(
            (Path(source_relative).parent / new_name).as_posix()
        )
        if destination.exists():
            flash("A file or folder with that name already exists.", "error")
            return redirect(url_for("index", path=parent_relative))

        try:
            source.rename(destination)
        except OSError as error:
            flash(f"Could not rename item: {error}", "error")
        else:
            file_store.move(source_relative, destination.relative_to(root).as_posix())
            flash("Item renamed.", "success")
        return redirect(url_for("index", path=parent_relative))

    @app.post("/delete")
    def delete_item():
        relative = normalized_relative(request.form.get("path", ""))
        target = resolve_path(relative)
        if not relative or not target.exists() or hidden_file(relative, target):
            return item_gone(relative)

        parent = target.parent.relative_to(root).as_posix()
        locked = item_locked(relative, target)
        if locked:
            flash(locked, "error")
            return redirect(url_for("index", path=parent if parent != "." else None), code=303)
        try:
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        except OSError as error:
            flash(f"Could not delete item: {error}", "error")
        else:
            file_store.remove(relative)
            flash("Item deleted.", "success")
        # 303 so Back or Reload shows the folder instead of sending the delete again.
        return redirect(url_for("index", path=parent if parent != "." else None), code=303)

    @app.post("/upload")
    def upload():
        current = normalized_relative(request.form.get("path", ""))
        destination = resolve_path(current)
        if not destination.is_dir():
            abort(404)

        uploads = request.files.getlist("files") + request.files.getlist("folder_files")
        visibility = request.form.get("visibility", "public")
        visibility = visibility if visibility in FILE_VISIBILITIES else "public"
        saved = 0
        for upload_file in uploads:
            original = upload_file.filename or ""
            if not original:
                continue
            original = original.replace("\\", "/")
            relative = relative_path(original)
            if not relative.parts:
                continue
            safe_name = secure_filename(relative.name)
            if not safe_name:
                flash(f"Skipped an invalid filename: {relative.name}", "error")
                continue

            relative = relative.with_name(safe_name)
            target = resolve_path((Path(current) / relative).as_posix())
            target.parent.mkdir(parents=True, exist_ok=True)
            target = resolve_path((Path(current) / relative).as_posix())
            if target.is_dir():
                flash(f"Skipped a folder named {safe_name}.", "error")
                continue
            target_relative = target.relative_to(root).as_posix()
            if target.is_file() and not file_manageable(file_store.get(target_relative)):
                flash(f"Skipped {safe_name}: a file with that name belongs to someone else.", "error")
                continue
            upload_file.save(target)
            file_store.claim(target_relative, g.user["id"], visibility)
            saved += 1

        if saved:
            activity_log.add(g.user["id"], "files", "uploaded", f"{saved} file(s) to /{current}")
            flash(f"Uploaded {saved} file(s).", "success")
        elif not uploads:
            flash("Choose at least one file to upload.", "error")
        # The Files page uploads with a progress bar and then opens this address itself.
        if request.headers.get("X-Upload-Progress"):
            return jsonify(redirect=url_for("index", path=current or None))
        return redirect(url_for("index", path=current))

    @app.get("/download/<path:relative>")
    def download(relative):
        target = resolve_path(relative)
        relative = normalized_relative(relative)
        if target.is_file():
            if not file_visible(file_store.get(relative)):
                abort(404)
            file_store.count_download(relative)
            return send_file(target, as_attachment=True, download_name=target.name)
        if not target.is_dir():
            abort(404)

        # Other people's private files are left out of the ZIP.
        hidden = {meta["path"] for meta in file_store.inside(relative) if not file_visible(meta)}
        archive_file = tempfile.TemporaryFile()
        with zipfile.ZipFile(archive_file, "w", zipfile.ZIP_DEFLATED) as archive:
            for item in target.rglob("*"):
                if item.is_symlink():
                    continue
                if item.is_file() and item.relative_to(root).as_posix() not in hidden:
                    archive.write(item, item.relative_to(target.parent))
        # Say how big the ZIP is so the browser can show download progress.
        size = archive_file.seek(0, os.SEEK_END)
        archive_file.seek(0)
        response = send_file(
            archive_file,
            as_attachment=True,
            download_name=f"{target.name}.zip",
            mimetype="application/zip",
        )
        response.content_length = size
        return response

    # ---------------------------------------------------------------- Mediaz

    def mediaz_tracks():
        """Every audio and video file in Files this person may see, in folder order."""
        found = []
        for directory, folders, names in os.walk(root):
            folders[:] = sorted(name for name in folders if not (Path(directory) / name).is_symlink())
            for name in sorted(names, key=str.lower):
                path = Path(directory) / name
                if not path.is_symlink() and file_kind(path) in ("audio", "video"):
                    found.append(path)
        tracks = []
        for start in range(0, len(found), 500):  # A few hundred paths per query keeps SQLite happy.
            chunk = {path.relative_to(root).as_posix(): path for path in found[start:start + 500]}
            metas = file_store.for_paths(chunk)
            for relative, path in chunk.items():
                if not file_visible(metas.get(relative)):
                    continue
                folder = path.parent.relative_to(root).as_posix()
                tracks.append({"path": relative, "name": path.stem, "kind": file_kind(path),
                               "folder": "" if folder == "." else folder,
                               "url": url_for("mediaz_play", relative=relative)})
                if len(tracks) >= MEDIAZ_LIMIT:
                    return tracks
        return tracks

    @app.get("/mediaz")
    def mediaz_page():
        return render_template("mediaz.html", tracks=mediaz_tracks(), limit=MEDIAZ_LIMIT,
                               accept=",".join(["audio/*", "video/*", *MEDIAZ_TYPES]))

    @app.get("/mediaz/play/<path:relative>")
    def mediaz_play(relative):
        """Streams one file to the player. Range requests let people jump anywhere in a song or video."""
        target = resolve_path(relative)
        relative = normalized_relative(relative)
        if not target.is_file() or file_kind(target) not in ("audio", "video"):
            abort(404)
        if not file_visible(file_store.get(relative)):
            abort(404)
        return send_file(target, mimetype=MEDIAZ_TYPES.get(target.suffix.lower()), conditional=True)

    @app.get("/mediaz/youtube")
    def mediaz_youtube():
        """Searches YouTube (or reads a pasted link) for videos to add to the playlist."""
        query = request.args.get("q", "").strip()
        if not query:
            return jsonify(videos=[])
        try:
            videos = youtube.search(query)
        except youtube.YouTubeError as error:
            return jsonify(error=str(error)), 502
        return jsonify(videos=videos)

    convert_tools = {
        "word2pdf": converters.WORD_EXTENSIONS,
        "pdf2word": converters.PDF_EXTENSIONS,
        "image2pdf": converters.IMAGE_EXTENSIONS,
        "pdf2image": converters.PDF_EXTENSIONS,
        "pdfmerge": converters.PDF_EXTENSIONS,
    }
    multi_file_tools = {"image2pdf", "pdfmerge"}
    max_convert_bytes = 200 * 1024 * 1024

    def download_stem(filename):
        # Keep non-English names (e.g. Thai) for the download, minus path and unsafe characters.
        name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
        stem = "".join(
            char for char in Path(name).stem if char.isprintable() and char not in '<>:"/\\|?*'
        ).strip(" .")
        return stem[:100] or "converted"

    @app.get("/chat")
    def chat_page():
        conversations = chat_store.conversations(g.user["id"])
        conversation_id = request.args.get("id", type=int)
        starting_new = request.args.get("new") == "1"
        selected = None
        if conversation_id is not None:
            selected = chat_store.conversation(conversation_id, g.user["id"])
            if selected is None:
                abort(404)
        elif conversations and not starting_new:
            selected = conversations[0]
        return render_template(
            "chat.html",
            conversations=conversations,
            selected=selected,
            messages=chat_store.messages(selected["id"]) if selected else [],
            configured=chat.is_configured(),
            provider=chat.provider(),
            assistant=chat.assistant_name(),
            telegram_enabled=bool(chat.setting("TELEGRAM_BOT_TOKEN")),
            # On phones the conversation replaces the list only when one was explicitly opened.
            explicit=conversation_id is not None or starting_new,
        )

    @app.post("/chat/send")
    def chat_send():
        text = request.form.get("message", "").strip()
        if not text:
            return jsonify(error="Type a message first."), 400
        if len(text) > 20000:
            return jsonify(error="Messages can be at most 20,000 characters."), 400
        conversation_id = request.form.get("conversation_id", type=int)
        if conversation_id is None or chat_store.conversation(conversation_id, g.user["id"]) is None:
            conversation_id = chat_store.create(g.user["id"])
        user_message_id = chat_store.add(conversation_id, "user", text, "web")
        activity_log.add(g.user["id"], "chat", "sent a message", text)
        history = chat_store.messages(conversation_id)

        def events():
            def line(payload):
                return json.dumps(payload, ensure_ascii=False) + "\n"

            yield line({"type": "start", "conversation_id": conversation_id, "user_message_id": user_message_id})
            replies = chat.stream_reply(history)
            try:
                while True:
                    yield line(next(replies))
            except StopIteration as done:
                reply = done.value
            except chat.ChatError as error:
                yield line({"type": "error", "error": str(error)})
                return
            except Exception:
                app.logger.exception("Chat reply failed")
                yield line({"type": "error", "error": "Something went wrong while the AI was replying."})
                return
            message_id = chat_store.add(conversation_id, "assistant", reply, "web") if reply else None
            yield line({"type": "done", "message_id": message_id})

        return Response(
            events(),
            mimetype="application/x-ndjson",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/chat/<int:conversation_id>/messages")
    def chat_messages(conversation_id):
        if chat_store.conversation(conversation_id, g.user["id"]) is None:
            abort(404)
        after_id = request.args.get("after", default=0, type=int)
        return jsonify(messages=chat_store.messages(conversation_id, after_id))

    @app.get("/chat/message/<int:message_id>/code.zip")
    def chat_code_zip(message_id):
        message = chat_store.message(message_id, g.user["id"])
        files = chat.code_files(message["content"]) if message and message["role"] == "assistant" else []
        if not files:
            abort(404)
        return send_file(
            io.BytesIO(chat.code_zip(files)),
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"chat-{message['conversation_id']}-code-{message_id}.zip",
        )

    @app.post("/chat/<int:conversation_id>/delete")
    def chat_delete(conversation_id):
        conversation = chat_store.conversation(conversation_id, g.user["id"])
        if conversation is None or not chat_store.delete(conversation_id, g.user["id"]):
            abort(404)
        activity_log.add(g.user["id"], "chat", "deleted a chat", conversation["title"])
        flash("Chat deleted.", "success")
        return redirect(url_for("chat_page"))

    def telegram_status(saved):
        """The connection state the Telegram bot last reported, for the Settings page."""
        if not chat.setting("TELEGRAM_BOT_TOKEN"):
            return {"state": "off", "message": "No bot token is set, so the bot is off."}
        try:
            status = json.loads(saved.get("TELEGRAM_STATUS") or "{}")
        except ValueError:
            status = {}
        if not status.get("state") or status["state"] == "off":
            return {"state": "pending", "message": "Waiting for the bot to connect (up to a minute after saving)."}
        if time.time() - status.get("at", 0) > 24 * 3600 and status["state"] != "running":
            status["message"] += " (last checked over a day ago)"
        return status

    def settings_view(values=None, errors=None, section=None):
        saved = settings_store.all()
        groups = []
        for group in SETTING_GROUPS:
            if section and group["section"] != section:
                continue
            fields = []
            for field in group["fields"]:
                name = field["name"]
                environment = os.environ.get(name, "").strip()
                if name in saved:
                    source, current = "saved", saved[name]
                elif environment:
                    source, current = "environment", environment
                else:
                    source, current = "default", field.get("default", "")
                item = {
                    **field,
                    "source": source,
                    "is_set": bool(current),
                    "has_env": bool(environment),
                    "error": (errors or {}).get(name),
                }
                if name == "LOCAL_AI_MODEL":
                    models = chat.parse_models((values or {}).get("LOCAL_AI_MODELS", "")) or chat.local_models()
                    chosen = (values or {}).get(name, current)
                    if chosen and chosen not in models:
                        models.append(chosen)
                    item["options"] = [(model, model) for model in models]
                if field.get("secret"):
                    # Never send secrets back to the browser; show only the last characters.
                    item["hint"] = f"…{current[-4:]}" if len(current) >= 12 else ""
                else:
                    item["value"] = (values or {}).get(name, current)
                fields.append(item)
            extra = {"status": telegram_status(saved)} if group.get("key") == "telegram" else {}
            groups.append({**group, **extra, "fields": fields})
        return groups

    def section_fields(section):
        return {field["name"]: field for group in SETTING_GROUPS if group["section"] == section
                for field in group["fields"]}

    def read_settings_form(fields):
        """Return ({name: value or None}, {name: error}) for these fields from the posted settings form."""
        saved = settings_store.all()
        changes, errors = {}, {}
        for name, field in fields.items():
            if field.get("secret"):
                if request.form.get(f"clear_{name}"):
                    changes[name] = None
                    continue
                value = request.form.get(name, "").strip()
                if name == "LOCAL_AI_API_KEY":
                    value = re.sub(r"(?i)^bearer\s+", "", value)  # Pasted along with the key.
                if not value:
                    continue  # Blank keeps the current secret.
            else:
                value = request.form.get(name, "").strip().replace("\r\n", "\n")
                if name == "TELEGRAM_ALLOWED_USERS":
                    value = ",".join(part for part in re.split(r"[\s,]+", value) if part)
                elif name == "LOCAL_AI_MODELS":
                    value = "\n".join(chat.parse_models(value))
                fallback = os.environ.get(name, "").strip() or field.get("default", "")
                if value == fallback:
                    # Matches what the server would use anyway, so don't pin it.
                    changes[name] = None
                    continue
                if not value:
                    changes[name] = "" if fallback else None
                    continue

            if name in ("CHAT_MODEL", "LOCAL_AI_MODEL") and not MODEL_ID.fullmatch(value):
                errors[name] = "Enter a model ID such as claude-opus-5-5."
            elif name == "CHAT_EFFORT" and value not in {key for key, _ in field["options"]}:
                errors[name] = "Choose low, medium, or high."
            elif name == "CHAT_PROVIDER" and value not in {key for key, _ in field["options"]}:
                errors[name] = "Choose Claude or Local AI."
            elif name == "LOCAL_AI_MODELS" and not all(MODEL_ID.fullmatch(model) for model in value.splitlines()):
                errors[name] = "Each line must be one model ID, such as qwen3/qwen3.6-35b."
            elif name == "LOCAL_AI_MODEL" and value not in (
                chat.parse_models(request.form.get("LOCAL_AI_MODELS", "")) or chat.DEFAULT_LOCAL_MODELS
            ):
                errors[name] = "Choose a model from the Models list."
            elif name == "LOCAL_AI_URL" and not LOCAL_URL.fullmatch(value):
                errors[name] = "Enter an address that starts with http:// or https://."
            elif name == "LOCAL_AI_API_KEY" and any(c.isspace() for c in value):
                errors[name] = "API keys can't contain spaces."
            elif name == "CHAT_INSTRUCTIONS" and len(value) > 4000:
                errors[name] = "Keep instructions under 4,000 characters."
            elif name == "TELEGRAM_ALLOWED_USERS" and not TELEGRAM_USERS.fullmatch(value):
                errors[name] = "Use numeric Telegram user IDs separated by commas."
            elif name == "TELEGRAM_BOT_TOKEN" and value != saved.get(name):
                if not TELEGRAM_TOKEN.fullmatch(value):
                    errors[name] = "This doesn't look like a bot token from @BotFather."
                else:
                    try:
                        verify_telegram_token(value)
                    except ValueError as error:
                        errors[name] = str(error)
            elif name.startswith("GOOGLE_") and (len(value) > 500 or any(c.isspace() for c in value)):
                errors[name] = "This can't contain spaces. Paste it again without any spaces."
            elif name == "ANTHROPIC_API_KEY" and (len(value) < 20 or any(c.isspace() for c in value)):
                errors[name] = "This doesn't look like an Anthropic API key."
            changes[name] = value
        return changes, errors

    def server_info():
        # Changing these needs a restart, so they are shown but not editable.
        return [
            ("App version", APP_VERSION),
            ("Shared files folder", str(root)),
            ("Feed photos and videos folder", str(feed_media_dir)),
            ("Notes and chat database", "PostgreSQL" if database_url else "SQLite"),
            ("Session and cache store", "Redis" if cache is not None else "Signed cookies, no cache"),
            ("Fixed session key (FILES_SECRET_KEY)", "Set" if os.environ.get("FILES_SECRET_KEY") else "Not set"),
            ("Largest upload", "5 GB"),
        ]

    # ------------------------------------------------------- system & backups
    backup_setting = app.config.get("BACKUP_DIR") or os.environ.get("BACKUP_DIR", "")
    backup_dir = Path(backup_setting).resolve() if backup_setting else None

    def age_text(seconds):
        minutes = int(seconds // 60)
        if minutes < 1:
            return "just now"
        if minutes < 60:
            return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
        hours = minutes // 60
        if hours < 48:
            return f"{hours} hour{'s' if hours != 1 else ''} ago"
        return f"{hours // 24} days ago"

    def backup_schedule():
        """How often the backup service runs and how many dumps it keeps.

        Saved on Settings as backups/.schedule, which scripts/db-backup.sh reads before each run.
        """
        schedule = {"interval_hours": int(os.environ.get("BACKUP_INTERVAL_HOURS") or 6),
                    "keep": int(os.environ.get("BACKUP_KEEP") or 28)}
        try:
            for line in (backup_dir / ".schedule").read_text().splitlines():
                match = re.fullmatch(r"(interval_hours|keep)=(\d{1,4})", line.strip())
                if match and int(match[2]) > 0:
                    schedule[match[1]] = int(match[2])
        except (OSError, TypeError):
            pass
        return schedule

    def backup_files():
        """Dumps in the backup folder, newest first."""
        if backup_dir is None or not backup_dir.is_dir():
            return []
        now = time.time()
        files = []
        for path in backup_dir.iterdir():
            if path.is_file() and BACKUP_NAME.fullmatch(path.name):
                stat = path.stat()
                files.append({"name": path.name, "size": stat.st_size, "mtime": stat.st_mtime,
                              "age": age_text(now - stat.st_mtime),
                              "when": datetime.fromtimestamp(stat.st_mtime, timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                              "safety": path.name.startswith("pre-restore-")})
        return sorted(files, key=lambda item: item["mtime"], reverse=True)

    def disk_status(free, total):
        free_gb, free_share = free / 1024 ** 3, free / total if total else 0
        if free_gb < 1 or free_share < 0.03:
            return "problem"
        return "warning" if free_gb < 5 or free_share < 0.10 else "ok"

    def run_system_checks():
        """Each check: {key, title, status (ok, warning or problem), detail}."""
        checks = []

        def add(key, title, status, detail):
            checks.append({"key": key, "title": title, "status": status, "detail": detail})

        try:
            with notes_connection() as connection:
                if database_url:
                    size = connection.execute("SELECT pg_database_size(current_database()) AS size").fetchone()["size"]
                    add("database", "Database", "ok", f"PostgreSQL is answering · {size / 1048576:.1f} MB")
                else:
                    connection.execute("SELECT 1").fetchone()
                    add("database", "Database", "ok", "SQLite is answering")
        except Exception as error:
            add("database", "Database", "problem", f"The database isn't answering: {error}")

        if cache is None:
            add("redis", "Redis", "ok", "Not used on this server")
        else:
            try:
                memory = cache.info("memory")
                used, limit = memory.get("used_memory", 0), memory.get("maxmemory", 0)
                if limit and used / limit >= 0.9:
                    add("redis", "Redis", "warning", f"Memory {used / limit:.0%} full; the oldest sessions will be dropped")
                else:
                    add("redis", "Redis", "ok", f"Answering · {used / 1048576:.1f} MB used"
                        + (f" of {limit / 1048576:.0f} MB" if limit else ""))
            except cache_errors as error:
                add("redis", "Redis", "problem", f"Redis isn't answering: {error}")

        usage = shutil.disk_usage(root)
        detail = f"{usage.free / 1024 ** 3:.1f} GB free of {usage.total / 1024 ** 3:.0f} GB ({usage.free / usage.total:.0%})"
        status = disk_status(usage.free, usage.total)
        add("disk", "Disk space", status, {"problem": "Almost full: ", "warning": "Getting full: "}.get(status, "") + detail)

        if backup_dir is None:
            add("backups", "Backups", "warning", "Backups aren't set up on this server (BACKUP_DIR).")
        else:
            dumps = [item for item in backup_files() if not item["safety"]]
            interval = backup_schedule()["interval_hours"] * 3600
            error_file = backup_dir / ".last-error"
            failed = error_file.is_file() and (not dumps or error_file.stat().st_mtime > dumps[0]["mtime"])
            if failed:
                add("backups", "Backups", "problem",
                    "The last backup failed: " + error_file.read_text(errors="replace").strip()[:300])
            elif not dumps:
                add("backups", "Backups", "problem", "There are no backups yet. Is the backup service running?")
            else:
                age = time.time() - dumps[0]["mtime"]
                detail = f"Last backup {dumps[0]['age']} · {len(dumps)} kept"
                if age > 2 * interval + 3600:
                    add("backups", "Backups", "problem", f"{detail}. The backup service may have stopped.")
                elif age > interval + 3600:
                    add("backups", "Backups", "warning", f"{detail}. The next one is late.")
                else:
                    add("backups", "Backups", "ok", detail)
        return checks

    def check_and_alert():
        """Runs the checks and tells administrators about each one that changed since the last run."""
        checks = run_system_checks()
        activity_log.prune()  # The check runs regularly, so old activity is cleared here too.
        convert_log.prune()
        chat_error_log.prune()
        try:
            previous = json.loads(settings_store.get(SYSTEM_CHECK_STATE) or "{}").get("status", {})
        except ValueError:
            previous = {}
        admins = user_store.admin_ids()
        with app.test_request_context():
            link = url_for("settings_section", section="system")
            for check in checks:
                before = previous.get(check["key"], "ok")
                if check["status"] == before:
                    continue
                if check["status"] == "ok":
                    message = f"System check: {check['title']} is OK again."
                else:
                    message = f"System check · {SYSTEM_STATUSES[check['status']]}: {check['title']}. {check['detail']}"
                notification_store.add(admins, None, "system", message, link)
        settings_store.save({SYSTEM_CHECK_STATE: json.dumps({
            "status": {check["key"]: check["status"] for check in checks},
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        })})
        return checks

    def last_automatic_check():
        try:
            return json.loads(settings_store.get(SYSTEM_CHECK_STATE) or "{}").get("checked_at")
        except ValueError:
            return None

    @app.cli.command("system-check")
    def system_check_command():
        """Runs the system checks once and alerts administrators about changes."""
        for check in check_and_alert():
            print(f"{SYSTEM_STATUSES[check['status']]:8} {check['title']}: {check['detail']}")

    # Only the web app checks automatically (SYSTEM_CHECK_MINUTES in docker-compose.yml),
    # not the Telegram bot, which also builds the app.
    check_minutes = int(app.config.get("SYSTEM_CHECK_MINUTES") or os.environ.get("SYSTEM_CHECK_MINUTES") or 0)
    if check_minutes > 0 and not app.config.get("TESTING"):
        def check_loop():
            time.sleep(60)  # Let the database and Redis settle after a start.
            while True:
                try:
                    check_and_alert()
                except Exception:
                    app.logger.exception("System check failed")
                time.sleep(check_minutes * 60)

        threading.Thread(target=check_loop, name="system-check", daemon=True).start()

    def system_summary():
        checks = run_system_checks()
        bad = [check for check in checks if check["status"] != "ok"]
        if bad:
            return f"{len(bad)} need{'s' if len(bad) == 1 else ''} attention: " + ", ".join(c["title"] for c in bad)
        dumps = [item for item in backup_files() if not item["safety"]]
        return "All checks OK" + (f" · last backup {dumps[0]['age']}" if dumps else "")

    # ------------------------------------------------------- system dashboard
    started_at = time.time()

    def worst(statuses):
        return max(statuses, key=["ok", "warning", "problem"].index, default="ok")

    def size_text(size):
        return f"{size / 1024 ** 3:.1f} GB" if size >= 1024 ** 3 else f"{size / 1048576:.0f} MB"

    def dashboard_disks():
        """The disks holding the app's data; folders on the same disk are listed together."""
        places = [("Shared files", root), ("Feed photos and videos", feed_media_dir)]
        if backup_dir is not None:
            places.append(("Database backups", backup_dir))
        if not database_url:
            places.append(("Database", Path(app.config["NOTES_DATABASE"]).expanduser().resolve().parent))
        disks = {}
        for label, path in places:
            try:
                device, usage = path.stat().st_dev, shutil.disk_usage(path)
            except OSError:
                continue
            if device in disks:
                disks[device]["labels"].append(label)
                continue
            used = usage.total - usage.free
            disks[device] = {"labels": [label], "total": usage.total, "used": used, "free": usage.free,
                             "percent": round(100 * used / usage.total) if usage.total else 0,
                             "status": disk_status(usage.free, usage.total)}
        return list(disks.values())

    def run_speed_test():
        """Times writing and reading a file on the shared files disk, and the database and Redis."""
        size = int(app.config.get("SPEED_TEST_MB") or SPEED_TEST_MB) * 1048576
        result = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), "size": size}

        def timed(run, times=5):
            start = time.perf_counter()
            for _ in range(times):
                run()
            return (time.perf_counter() - start) / times * 1000

        try:
            handle, name = tempfile.mkstemp(prefix=".speed-test-", dir=root)
            try:
                block, written = os.urandom(1048576), 0
                start = time.perf_counter()
                while written < size:
                    written += os.write(handle, block[:size - written])
                os.fsync(handle)
                result["write"] = size / max(time.perf_counter() - start, 1e-6)
                if hasattr(os, "posix_fadvise"):
                    os.posix_fadvise(handle, 0, 0, os.POSIX_FADV_DONTNEED)  # Read from the disk, not memory.
                os.lseek(handle, 0, os.SEEK_SET)
                start = time.perf_counter()
                while os.read(handle, 1048576):
                    pass
                result["read"] = size / max(time.perf_counter() - start, 1e-6)
            finally:
                os.close(handle)
                os.unlink(name)
        except OSError as error:
            result["disk_error"] = str(error)
        try:
            with notes_connection() as connection:
                result["database_ms"] = timed(lambda: connection.execute("SELECT 1").fetchone())
        except Exception as error:
            result["database_error"] = str(error)
        if cache is not None:
            try:
                result["redis_ms"] = timed(cache.ping)
            except cache_errors as error:
                result["redis_error"] = str(error)
        settings_store.save({SPEED_TEST_STATE: json.dumps(result)})
        return result

    def last_speed_test():
        try:
            return json.loads(settings_store.get(SPEED_TEST_STATE) or "{}")
        except ValueError:
            return {}

    def dashboard_panels(checks=None):
        """Docker, disks, speed and power: each {key, title, icon, status, rows}; a row is
        {label, value, status, percent (for a bar, or None)}."""
        checks = {check["key"]: check for check in (checks or run_system_checks())}

        def row(label, value, status="ok", percent=None):
            return {"label": label, "value": value, "status": status, "percent": percent}

        docker = docker_info()
        rows = [row("Running in Docker", f"Yes · container {docker['container']}" if docker["in_docker"]
                    else "No, directly on the server computer"),
                row("App running for", duration_text(time.time() - started_at))]
        if docker["memory_used"] is not None:
            limit = docker["memory_limit"]
            share = docker["memory_used"] / limit if limit else None
            rows.append(row("Container memory",
                            f"{size_text(docker['memory_used'])} of {size_text(limit)}" if limit
                            else f"{size_text(docker['memory_used'])} used, no limit",
                            "problem" if share and share >= 0.95 else "warning" if share and share >= 0.85 else "ok",
                            round(100 * share) if share is not None else None))
        rows.append(row("CPUs", f"{docker['cpu_limit']:g} of {docker['cpus']}" if docker["cpu_limit"]
                        else f"{docker['cpus']}"))
        for key in ("database", "redis", "backups"):
            if key in checks:
                rows.append(row(checks[key]["title"], checks[key]["detail"], checks[key]["status"]))
        bot = telegram_status(settings_store.all())
        rows.append(row("Telegram bot", bot.get("message") or bot["state"],
                        {"running": "ok", "off": "ok", "pending": "warning"}.get(bot["state"], "problem")))
        panels = [{"key": "docker", "title": "Docker", "icon": "🐳", "rows": rows}]

        rows = [row(", ".join(disk["labels"]),
                    f"{size_text(disk['free'])} free of {size_text(disk['total'])} · {disk['percent']}% used",
                    disk["status"], disk["percent"]) for disk in dashboard_disks()]
        panels.append({"key": "disks", "title": "Disks (HDD)", "icon": "💽",
                       "rows": rows or [row("Disks", "Couldn't read the disks", "warning")]})

        test = last_speed_test()
        if not test:
            rows = [row("Last test", "Not tested yet. Press Test speed.")]
        else:
            rows = [row("Last test", f"{test['at']} UTC with a {size_text(test['size'])} file")]
            if "disk_error" in test:
                rows.append(row("Disk", f"Couldn't test: {test['disk_error']}", "problem"))
            else:
                for label, key in (("Disk write", "write"), ("Disk read", "read")):
                    speed = test[key] / 1048576
                    rows.append(row(label, f"{speed:,.0f} MB/s", "warning" if speed < 10 else "ok"))
            for label, key, slow in (("Database", "database", 50), ("Redis", "redis", 20)):
                if f"{key}_error" in test:
                    rows.append(row(label, f"Couldn't test: {test[key + '_error']}", "problem"))
                elif f"{key}_ms" in test:
                    rows.append(row(label, f"{test[key + '_ms']:.1f} ms per query",
                                    "warning" if test[key + "_ms"] > slow else "ok"))
        panels.append({"key": "speed", "title": "Speed", "icon": "⚡", "rows": rows})

        power = host_power()
        rows = []
        if power["load"]:
            share = power["load"][0] / power["cpus"]
            rows.append(row("CPU load", f"{power['load'][0]:.2f} · {power['load'][1]:.2f} · {power['load'][2]:.2f}"
                            f" (1, 5, 15 min) on {power['cpus']} CPU{'s' if power['cpus'] != 1 else ''}",
                            "problem" if share >= 2 else "warning" if share >= 1 else "ok", min(100, round(100 * share))))
        if power["memory_total"] and power["memory_available"] is not None:
            used = power["memory_total"] - power["memory_available"]
            free_share = power["memory_available"] / power["memory_total"]
            rows.append(row("Memory", f"{size_text(used)} used of {size_text(power['memory_total'])}",
                            "problem" if free_share < 0.05 else "warning" if free_share < 0.10 else "ok",
                            round(100 * used / power["memory_total"])))
        if power["uptime"] is not None:
            rows.append(row("Server on for", duration_text(power["uptime"])))
        for sensor in power["temperatures"]:
            celsius = sensor["celsius"]
            rows.append(row(f"Temperature ({sensor['name']})", f"{celsius:.0f} °C",
                            "problem" if celsius >= 90 else "warning" if celsius >= 80 else "ok"))
        for supply in power["supplies"]:
            if supply["type"] in ("Battery", "UPS"):
                charging = supply["status"] or "Unknown"
                low = supply["capacity"] is not None and supply["capacity"] < 20
                rows.append(row(f"{supply['type']} ({supply['name']})",
                                (f"{supply['capacity']}% · " if supply["capacity"] is not None else "") + charging,
                                "problem" if low and charging == "Discharging" else
                                "warning" if charging == "Discharging" else "ok", supply["capacity"]))
            elif supply["online"] is not None:
                rows.append(row(f"Power ({supply['name']})", "Plugged in" if supply["online"] else "Unplugged",
                                "ok" if supply["online"] else "warning"))
        if not power["supplies"]:
            rows.append(row("Power supply", "The server computer doesn't report its power supply or battery here."))
        panels.append({"key": "power", "title": "Power & load", "icon": "🔋", "rows": rows})

        for panel in panels:
            panel["status"] = worst(item["status"] for item in panel["rows"])
        return panels

    def dashboard_summary():
        bad = [panel["title"] for panel in dashboard_panels() if panel["status"] != "ok"]
        return "Needs attention: " + ", ".join(bad) if bad else "Docker, disks, speed and power all OK"

    def settings_summary():
        """One line per category for the Settings overview."""
        users = user_store.all()
        waiting = sum(1 for user in users if not user["is_active"])
        prefs = user_prefs(g.user)
        summary = {
            "account": "Profile photo set" if g.user["avatar"] else "No profile photo yet",
            "notifications": (f"{len(NOTIFY_KINDS) - len(prefs['mute'])} of {len(NOTIFY_KINDS)} kinds on"
                              + ("" if prefs["popups"] else " · pop-ups off")),
            "appearance": f"{THEMES[prefs['theme']]} · {LANGUAGES[prefs['language']]}",
        }
        if g.user["is_admin"]:
            summary.update({
                "users": f"{len(users)} account{'s' if len(users) != 1 else ''}"
                         + (f" · {waiting} waiting for approval" if waiting else ""),
                "ai": f"{'Local AI' if chat.provider() == 'local' else 'Claude'} · {chat.assistant_name()}"
                      if chat.is_configured() else "Not set up yet",
                "telegram": {"running": "Connected", "off": "Off", "pending": "Connecting"}.get(
                    telegram_status(settings_store.all())["state"], "Not connected"),
                "announcements": (lambda shown: f"{shown} showing" if shown else "None showing")(
                    sum(1 for item in announcement_store.all() if item["is_active"])),
                "server": f"Version {APP_VERSION}",
                "system": system_summary(),
                "dashboard": dashboard_summary(),
                "activity": f"{activity_log.count_since(24)} in the last 24 hours",
            })
        return summary, waiting

    def render_settings(section, status=200, **context):
        sections = [item for item in SETTINGS_SECTIONS if g.user["is_admin"] or not item["admin"]]
        summary, waiting = settings_summary()
        return render_template(
            "settings.html", section=SECTION_KEYS.get(section), sections=sections, summary=summary,
            waiting=waiting, **context,
        ), status

    def section_context(section, values=None, errors=None):
        if section == "ai":
            return {"groups": settings_view(values, errors, section), "chat_errors": chat_error_log.entries(),
                    "error_sources": CHAT_ERROR_SOURCES, "error_keep_days": CHAT_ERROR_KEEP_DAYS,
                    "errors_today": chat_error_log.count_since(24)}
        if section == "telegram":
            return {"groups": settings_view(values, errors, section)}
        if section == "google":
            return {"groups": settings_view(values, errors, section), "google_token": google_token_status()}
        if section == "users":
            return {"users": user_store.all(), "signup_mode": signup_mode(), "signup_modes": SIGNUP_MODES,
                    "post_counts": feed_store.post_counts()}
        if section == "server":
            return {"server": server_info()}
        if section == "announcements":
            return {"announcements": announcement_store.all(), "levels": ANNOUNCEMENT_LEVELS,
                    "limit": ANNOUNCEMENT_LIMIT, "shown": ANNOUNCEMENTS_SHOWN,
                    "form": session.pop("announcement_form", {})}
        if section == "activity":
            filters = {"username": request.args.get("user", "")[:60], "area": request.args.get("area", ""),
                       "query": request.args.get("q", "").strip()[:100]}
            if filters["area"] not in ACTIVITY_AREAS:
                filters["area"] = ""
            page_size = 100
            entries = activity_log.search(**filters, before_id=request.args.get("before", type=int),
                                          limit=page_size + 1)
            return {"entries": entries[:page_size], "more": len(entries) > page_size, "filters": filters,
                    "areas": ACTIVITY_AREAS, "people": activity_log.usernames(), "keep_days": ACTIVITY_KEEP_DAYS}
        if section == "system":
            return {"checks": run_system_checks(), "statuses": SYSTEM_STATUSES, "backups": backup_files(),
                    "schedule": backup_schedule(), "backup_ready": backup_dir is not None,
                    "backup_pending": backup_dir is not None and (backup_dir / ".backup-now").exists(),
                    "last_check": last_automatic_check(), "check_minutes": check_minutes}
        if section == "dashboard":
            return {"panels": dashboard_panels(), "statuses": SYSTEM_STATUSES, "sample_mb": SPEED_SAMPLE_MB,
                    "test_mb": int(app.config.get("SPEED_TEST_MB") or SPEED_TEST_MB)}
        if section == "notifications":
            return {"prefs": user_prefs(g.user), "kinds": NOTIFY_KINDS}
        if section == "appearance":
            return {"prefs": user_prefs(g.user), "themes": THEMES, "languages": LANGUAGES}
        if section == "account":
            return {"stats": feed_store.stats(g.user["id"])}
        return {}

    @app.get("/settings")
    def settings_page():
        """The overview: one card per category. On phones it is the menu."""
        return render_settings(None)

    @app.get("/settings/<section>")
    def settings_section(section):
        if section not in SECTION_KEYS:
            abort(404)
        if SECTION_KEYS[section]["admin"]:
            admin_required()
        return render_settings(section, **section_context(section))

    @app.post("/settings/<section>")
    def save_settings(section):
        if section not in ("ai", "telegram", "google"):
            abort(404)
        admin_required()
        fields = section_fields(section)
        changes, errors = read_settings_form(fields)
        if errors:
            flash("Nothing was saved. Fix the highlighted settings and try again.", "error")
            values = {name: request.form.get(name, "") for name, field in fields.items() if not field.get("secret")}
            return render_settings(section, 400, **section_context(section, values, errors))
        if section == "google" and "GOOGLE_REFRESH_TOKEN" in changes:
            # Typed in by hand, so how long Google keeps it is unknown.
            changes.update({"GOOGLE_TOKEN_SAVED": utc_text() if changes["GOOGLE_REFRESH_TOKEN"] else None,
                            "GOOGLE_TOKEN_EXPIRES": None, "GOOGLE_TOKEN_SCOPE": None})
        settings_store.save(changes)
        flash("Settings saved.", "success")
        return redirect(url_for("settings_section", section=section), code=303)

    # Request #52: get a new Google refresh token here, like the OAuth 2.0 Playground, and test it.
    def utc_text(moment=None):
        return (moment or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")

    def google_token_status():
        """What the Google Docs page shows about the refresh token: the sign-in link, when it was saved and
        when Google stops accepting it (Google keeps it 7 days while the OAuth app is in Testing)."""
        client_id = chat.setting("GOOGLE_CLIENT_ID")
        saved = settings_store.all()
        expires = saved.get("GOOGLE_TOKEN_EXPIRES") or ""
        state = "off"
        if chat.setting("GOOGLE_REFRESH_TOKEN"):
            state = "ok"
            if expires:
                left = (datetime.strptime(expires, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                        - datetime.now(timezone.utc))
                state = "expired" if left.total_seconds() <= 0 else "soon" if left < timedelta(days=2) else "ok"
        return {
            "ready": bool(client_id and chat.setting("GOOGLE_CLIENT_SECRET")),
            "auth_url": google_docs.authorization_url(client_id) if client_id else "",
            "redirect_uri": google_docs.PLAYGROUND_REDIRECT, "scope": google_docs.SCOPE,
            "state": state, "saved_at": saved.get("GOOGLE_TOKEN_SAVED") or "", "expires_at": expires,
            "token_scope": saved.get("GOOGLE_TOKEN_SCOPE") or "",
        }

    def google_redirect():
        return redirect(url_for("settings_section", section="google", _anchor="google-token"), code=303)

    @app.post("/settings/google/token")
    def google_token_exchange():
        """Swap the authorization code from Google's sign-in for a refresh token and save it."""
        admin_required()
        client_id, client_secret = chat.setting("GOOGLE_CLIENT_ID"), chat.setting("GOOGLE_CLIENT_SECRET")
        if not (client_id and client_secret):
            flash("Save the OAuth client ID and secret first.", "error")
            return google_redirect()
        code = google_docs.parse_code(request.form.get("code", "")[:4000])
        try:
            answer = google_docs.exchange_code(client_id, client_secret, code)
        except google_docs.GoogleDocsError as error:
            flash(f"No new refresh token was saved. {error}", "error")
            return google_redirect()
        now = datetime.now(timezone.utc)
        lasts = answer.get("refresh_token_expires_in")
        expires = utc_text(now + timedelta(seconds=int(lasts))) if str(lasts or "").isdigit() else None
        settings_store.save({"GOOGLE_REFRESH_TOKEN": answer["refresh_token"], "GOOGLE_TOKEN_SAVED": utc_text(now),
                             "GOOGLE_TOKEN_EXPIRES": expires, "GOOGLE_TOKEN_SCOPE": answer.get("scope") or None})
        activity_log.add(g.user["id"], "support", "got a new Google refresh token", answer.get("scope") or "")
        flash("A new refresh token is saved and Google Docs uses it now"
              + (f". Google accepts it until {expires[:16]} UTC; get a new one before then." if expires else "."),
              "success")
        return google_redirect()

    @app.post("/settings/google/test")
    def google_token_test():
        """Ask Google for an access token with the saved refresh token and say how it went."""
        admin_required()
        if not google_docs.configured(chat.setting):
            flash("Google Docs isn't connected yet: save the client ID and secret and get a refresh token.", "error")
            return google_redirect()
        try:
            answer = google_docs.refresh(*(chat.setting(name) for name in google_docs.SETTINGS))
        except google_docs.GoogleDocsError as error:
            hint = " The refresh token has expired or was taken back: get a new one below." if error.status in (
                400, 401) else ""
            flash(f"The test failed. {error}{hint}", "error")
            return google_redirect()
        minutes = int(answer.get("expires_in") or 0) // 60
        flash(f"Google Docs is connected: Google gave an access token good for {minutes} minutes"
              + (f" ({answer['scope']})." if answer.get("scope") else "."), "success")
        return google_redirect()

    @app.post("/settings/ai/test")
    def chat_test():
        """Send a short message to the AI with the saved settings and say how it went."""
        admin_required()
        try:
            seconds, reply = chat.test_connection()
        except chat.ChatError as error:
            flash(f"The test failed: {error} It was saved to the error log below.", "error")
        except Exception:
            app.logger.exception("Chat connection test failed")
            flash("The test failed with an unexpected error. It was saved to the error log below.", "error")
        else:
            reply = " ".join(reply.split())
            reply = reply if len(reply) <= 200 else reply[:199] + "…"
            flash(f"{chat.assistant_name()} answered in {seconds:.1f} seconds: {reply}", "success")
        return redirect(url_for("settings_section", section="ai", _anchor="chat-test"), code=303)

    @app.post("/settings/ai/errors/clear")
    def chat_errors_clear():
        admin_required()
        chat_error_log.clear()
        flash("Chat AI error log cleared.", "success")
        return redirect(url_for("settings_section", section="ai", _anchor="chat-errors"), code=303)

    @app.post("/settings/system/check")
    def system_check_now():
        admin_required()
        checks = check_and_alert()
        bad = sum(1 for check in checks if check["status"] != "ok")
        flash("Everything checked: all OK." if not bad else f"Checked: {bad} need attention.",
              "success" if not bad else "error")
        return redirect(url_for("settings_section", section="system"), code=303)

    @app.post("/settings/dashboard/speed")
    def dashboard_speed_test():
        admin_required()
        result = run_speed_test()
        if "disk_error" in result:
            flash(f"The disk speed test failed: {result['disk_error']}", "error")
        else:
            flash(f"Speed tested: the disk writes {result['write'] / 1048576:,.0f} MB/s and reads "
                  f"{result['read'] / 1048576:,.0f} MB/s.", "success")
        return redirect(url_for("settings_section", section="dashboard", _anchor="speed"), code=303)

    @app.get("/settings/dashboard/sample")
    def dashboard_speed_sample():
        """Random bytes for the browser to download, to measure the network to the server."""
        admin_required()
        megabytes = min(max(request.args.get("mb", SPEED_SAMPLE_MB, type=int), 1), 32)
        block = os.urandom(1048576)
        return Response((block for _ in range(megabytes)), mimetype="application/octet-stream",
                        headers={"Content-Length": str(megabytes * 1048576), "Cache-Control": "no-store"})

    @app.post("/settings/system/backup")
    def backup_now():
        """Asks the backup service for a backup; it looks for this file every 30 seconds."""
        admin_required()
        if backup_dir is None:
            abort(404)
        (backup_dir / ".backup-now").write_text(datetime.now(timezone.utc).isoformat())
        flash("Backup started. It appears in the list within a minute; reload to see it.", "success")
        return redirect(url_for("settings_section", section="system", _anchor="backups"), code=303)

    @app.post("/settings/system/schedule")
    def save_backup_schedule():
        admin_required()
        if backup_dir is None:
            abort(404)
        try:
            interval = int(request.form.get("interval_hours", ""))
            keep = int(request.form.get("keep", ""))
        except ValueError:
            interval = keep = 0
        if not (1 <= interval <= 168 and 1 <= keep <= 500):
            flash("Back up every 1 to 168 hours, and keep 1 to 500 backups.", "error")
        else:
            (backup_dir / ".schedule").write_text(f"interval_hours={interval}\nkeep={keep}\n")
            flash(f"Saved: a backup every {interval} hour{'s' if interval != 1 else ''}, keeping the newest {keep}.",
                  "success")
        return redirect(url_for("settings_section", section="system", _anchor="schedule"), code=303)

    @app.get("/settings/system/backups/<name>")
    def download_backup(name):
        admin_required()
        if backup_dir is None or not BACKUP_NAME.fullmatch(name) or not (backup_dir / name).is_file():
            abort(404)
        return send_file(backup_dir / name, mimetype="application/octet-stream", as_attachment=True,
                         download_name=name)

    @app.post("/settings/announcements/add")
    def announcement_add():
        admin_required()
        message = " ".join(request.form.get("message", "").split())
        level = request.form.get("level", "")
        error = None
        if not message:
            error = "Write the announcement first."
        elif len(message) > ANNOUNCEMENT_LIMIT:
            error = f"Keep announcements under {ANNOUNCEMENT_LIMIT} characters."
        elif level not in ANNOUNCEMENT_LEVELS:
            error = "Choose how important the announcement is."
        if error:
            flash(error, "error")
            session["announcement_form"] = {"message": message[:ANNOUNCEMENT_LIMIT], "level": level}
        else:
            announcement_store.add(message, level, g.user["id"])
            flash("Announcement posted. It now floats at the top of every page.", "success")
        return redirect(url_for("settings_section", section="announcements"), code=303)

    @app.post("/settings/announcements/<int:announcement_id>/toggle")
    def announcement_toggle(announcement_id):
        admin_required()
        item = announcement_store.get(announcement_id)
        if item is None:
            flash("That announcement no longer exists.", "error")
        else:
            announcement_store.set_active(announcement_id, not item["is_active"])
            flash("Announcement turned off." if item["is_active"] else "Announcement turned on.", "success")
        return redirect(url_for("settings_section", section="announcements"), code=303)

    @app.post("/settings/announcements/<int:announcement_id>/delete")
    def announcement_delete(announcement_id):
        admin_required()
        if announcement_store.get(announcement_id) is None:
            flash("That announcement no longer exists.", "error")
        else:
            announcement_store.delete(announcement_id)
            flash("Announcement deleted.", "success")
        return redirect(url_for("settings_section", section="announcements"), code=303)

    @app.post("/settings/notifications")
    def save_notification_prefs():
        update_prefs(g.user, mute=[kind for kind in NOTIFY_KINDS if not request.form.get(f"kind_{kind}")],
                     popups=bool(request.form.get("popups")), show_balance=bool(request.form.get("show_balance")))
        flash("Notification choices saved.", "success")
        return redirect(url_for("settings_section", section="notifications"), code=303)

    @app.post("/settings/appearance")
    def save_appearance():
        theme = request.form.get("theme", "")
        if theme not in THEMES:
            flash("Choose Light, Dark or Match my device.", "error")
        else:
            update_prefs(g.user, theme=theme)
            flash(f"Appearance set to {THEMES[theme]}.", "success")
        return redirect(url_for("settings_section", section="appearance"), code=303)

    @app.post("/settings/appearance/language")
    def save_language():
        language = request.form.get("language", "")
        if language not in LANGUAGES:
            flash(translate("Choose one of the languages in the list.", user_prefs(g.user)["language"]), "error")
        else:
            update_prefs(g.user, language=language)
            flash(translate("Language set to {name}.", language, name=LANGUAGES[language]), "success")
        return redirect(url_for("settings_section", section="appearance"), code=303)

    @app.post("/settings/account/profile")
    def save_profile():
        bio = " ".join(request.form.get("bio", "").split())
        if len(bio) > 160:
            flash("Keep the few words about you under 160 characters.", "error")
            return redirect(url_for("settings_section", section="account"), code=303)
        avatar = g.user["avatar"]
        upload = request.files.get("avatar")
        if upload and upload.filename:
            try:
                new_avatar = save_avatar(upload)
            except ValueError as error:
                flash(str(error), "error")
                return redirect(url_for("settings_section", section="account"), code=303)
            remove_avatar(avatar)
            avatar = new_avatar
        elif request.form.get("remove_avatar"):
            remove_avatar(avatar)
            avatar = ""
        user_store.set_profile(g.user["id"], bio, avatar)
        flash("Profile saved.", "success")
        return redirect(url_for("settings_section", section="account"), code=303)

    def convert_log_context():
        everyone = bool(g.user["is_admin"])
        return {"log_entries": convert_log.entries(None if everyone else g.user["id"]),
                "log_everyone": everyone, "tool_names": CONVERT_TOOL_NAMES,
                "tts_max": converters.MAX_TTS_CHARACTERS}

    @app.get("/convert")
    def convert_page():
        return render_template("convert.html", **convert_log_context())

    @app.get("/convert/log")
    def convert_log_list():
        # The Convert page refreshes its log with this after each conversion.
        return render_template("_convert_log.html", **convert_log_context())

    @app.post("/convert/log/<int:entry_id>/delete")
    def convert_log_delete(entry_id):
        owner = convert_log.owner(entry_id)
        if owner is None or not (owner == g.user["id"] or g.user["is_admin"]):
            abort(404)
        convert_log.delete(entry_id)
        flash("Removed from the conversion log.", "success")
        return redirect(url_for("convert_page", _anchor="log"), code=303)

    @app.post("/convert/log/clear")
    def convert_log_clear():
        # Administrators can clear everyone's log; everyone else clears only their own.
        everyone = g.user["is_admin"] and request.form.get("scope") == "all"
        convert_log.clear(None if everyone else g.user["id"])
        flash("Conversion log cleared.", "success")
        return redirect(url_for("convert_page", _anchor="log"), code=303)

    @app.post("/convert/<tool>")
    def convert(tool):
        if tool not in convert_tools:
            abort(404)
        wants_json = request.headers.get("X-Requested-With") == "fetch"

        def fail(message, status=400):
            if wants_json:
                return jsonify(error=message), status
            flash(message, "error")
            return redirect(url_for("convert_page", _anchor=tool))

        if (request.content_length or 0) > max_convert_bytes:
            return fail("Files for conversion must be 200 MB or smaller in total.", 413)
        uploads = [upload for upload in request.files.getlist("files") if upload.filename]
        if not uploads:
            return fail("Choose a file to convert.")
        if tool not in multi_file_tools and len(uploads) > 1:
            return fail("Choose one file at a time for this conversion.")
        for upload in uploads:
            if Path(upload.filename).suffix.lower() not in convert_tools[tool]:
                return fail(f"“{download_stem(upload.filename)}” is not a supported file type here.")

        stem = download_stem(uploads[0].filename)
        file_names = [download_stem(upload.filename) + Path(upload.filename).suffix.lower() for upload in uploads]
        note = ""
        with tempfile.TemporaryDirectory(prefix="convert-") as temp_dir:
            workdir = Path(temp_dir)
            sources = []
            for index, upload in enumerate(uploads):
                source = workdir / f"input-{index:03d}{Path(upload.filename).suffix.lower()}"
                upload.save(source)
                sources.append(source)
            try:
                if tool == "word2pdf":
                    result = converters.word_to_pdf(sources[0], workdir)
                    download_name = f"{stem}.pdf"
                elif tool == "pdf2word":
                    ocr = request.form.get("ocr", "auto")
                    result, note = pdf_word.pdf_to_word(sources[0], workdir, ocr if ocr in ("auto", "on", "off") else "auto")
                    download_name = f"{stem}.docx"
                elif tool == "image2pdf":
                    page_size = request.form.get("page_size", "a4")
                    if page_size not in ("a4", "letter", "original"):
                        page_size = "a4"
                    result = converters.images_to_pdf(sources, workdir, page_size)
                    download_name = f"{stem}.pdf"
                elif tool == "pdfmerge":
                    names = [download_stem(upload.filename) for upload in uploads]
                    result = converters.merge_pdfs(sources, workdir, names)
                    download_name = f"{stem}-merged.pdf"
                else:
                    image_format = "jpg" if request.form.get("image_format") == "jpg" else "png"
                    dpi = {"96": 96, "150": 150, "300": 300}.get(request.form.get("dpi"), 150)
                    result = converters.pdf_to_images(
                        sources[0], workdir, image_format, dpi, name=stem
                    )
                    download_name = result.name
            except converters.ConversionError as error:
                convert_log.add(g.user["id"], tool, file_names, str(error), ok=False)
                return fail(str(error))

            output = tempfile.TemporaryFile()
            with result.open("rb") as handle:
                shutil.copyfileobj(handle, output)
            output.seek(0)
        convert_log.add(g.user["id"], tool, file_names, download_name + (f". {note}" if note else ""))
        activity_log.add(g.user["id"], "convert", "converted a file", ", ".join(file_names))

        response = send_file(
            output,
            as_attachment=True,
            download_name=download_name,
            mimetype=mimetypes.guess_type(download_name)[0] or "application/octet-stream",
        )
        if note:
            # Headers are Latin-1 only, so the note travels URL-encoded.
            response.headers["X-Convert-Note"] = quote(note)
        return response

    def read_text_upload(upload):
        # Text files from Thai Windows PCs are often in TIS-620 (cp874) rather than UTF-8.
        data = upload.read(converters.MAX_TTS_CHARACTERS * 4 + 4)
        for encoding in ("utf-8-sig", "utf-16", "cp874"):
            if encoding == "utf-16" and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
                continue
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        return None

    @app.post("/convert/tts")
    def convert_tts():
        # Text to speech: typed text, or a .txt file, read aloud into an MP3.
        wants_json = request.headers.get("X-Requested-With") == "fetch"

        def fail(message, status=400):
            if wants_json:
                return jsonify(error=message), status
            flash(message, "error")
            return redirect(url_for("convert_page", _anchor="tts"))

        if (request.content_length or 0) > max_convert_bytes:
            return fail("Text files for speech must be 200 MB or smaller.", 413)
        text = request.form.get("text", "")
        upload = request.files.get("files")
        stem = "speech"
        file_names = []
        if not text.strip() and upload and upload.filename:
            if Path(upload.filename).suffix.lower() != ".txt":
                return fail(f"“{download_stem(upload.filename)}” is not a text (.txt) file.")
            stem = download_stem(upload.filename)
            file_names = [stem + ".txt"]
            text = read_text_upload(upload)
            if text is None:
                return fail("Could not read that text file. Save it as UTF-8 text and try again.")
        if not file_names:
            words = " ".join(text.split())
            file_names = [f"Text: {words[:40]}{'…' if len(words) > 40 else ''}"]
        language = request.form.get("language", "th")
        slow = request.form.get("speed") == "slow"
        with tempfile.TemporaryDirectory(prefix="convert-") as temp_dir:
            try:
                result = converters.text_to_mp3(text, Path(temp_dir), language, slow)
            except converters.ConversionError as error:
                if text.strip():
                    convert_log.add(g.user["id"], "tts", file_names, str(error), ok=False)
                return fail(str(error))
            output = tempfile.TemporaryFile()
            with result.open("rb") as handle:
                shutil.copyfileobj(handle, output)
            output.seek(0)
        download_name = f"{stem}.mp3"
        convert_log.add(g.user["id"], "tts", file_names, download_name)
        activity_log.add(g.user["id"], "convert", "converted a file", ", ".join(file_names))
        return send_file(output, as_attachment=True, download_name=download_name, mimetype="audio/mpeg")

    def editor_workspace(doc_id):
        folder = pdf_editor.workspace(doc_id)
        if folder is None:
            abort(404)
        return folder

    @app.get("/convert/edit")
    def pdf_editor_start():
        return render_template("pdf_editor.html", doc_id=None, info=None)

    @app.post("/convert/edit/open")
    def pdf_editor_open():
        wants_json = request.headers.get("X-Requested-With") == "fetch"

        def fail(message, status=400):
            if wants_json:
                return jsonify(error=message), status
            flash(message, "error")
            return redirect(url_for("pdf_editor_start"))

        if (request.content_length or 0) > max_convert_bytes:
            return fail("PDFs to edit must be 200 MB or smaller.", 413)
        upload = request.files.get("files")
        if not upload or not upload.filename:
            return fail("Choose a PDF to edit.")
        if Path(upload.filename).suffix.lower() != ".pdf":
            return fail(f"“{download_stem(upload.filename)}” is not a PDF.")
        try:
            doc_id, _info = pdf_editor.create_workspace(upload, download_stem(upload.filename))
        except converters.ConversionError as error:
            return fail(str(error))
        url = url_for("pdf_editor_page", doc_id=doc_id)
        return jsonify(url=url) if wants_json else redirect(url)

    @app.get("/convert/edit/<doc_id>")
    def pdf_editor_page(doc_id):
        folder = pdf_editor.workspace(doc_id)
        if folder is None:
            flash("That PDF is no longer open. Open it again to keep editing.", "error")
            return redirect(url_for("pdf_editor_start"))
        return render_template("pdf_editor.html", doc_id=doc_id, info=pdf_editor.load_info(folder))

    @app.get("/convert/edit/<doc_id>/page/<int:number>.png")
    def pdf_editor_page_image(doc_id, number):
        image = pdf_editor.render_page(editor_workspace(doc_id), number, request.args.get("w", type=int))
        if image is None:
            abort(404)
        response = Response(image, mimetype="image/png")
        response.headers["Cache-Control"] = "private, max-age=3600"
        return response

    @app.get("/convert/edit/<doc_id>/page/<int:number>/text")
    def pdf_editor_page_text(doc_id, number):
        lines = pdf_editor.page_text(editor_workspace(doc_id), number)
        if lines is None:
            abort(404)
        return jsonify(lines=lines)

    @app.post("/convert/edit/<doc_id>/state")
    def pdf_editor_state(doc_id):
        try:
            pdf_editor.save_state(editor_workspace(doc_id), request.get_data())
        except (converters.ConversionError, ValueError) as error:
            return jsonify(error=str(error) or "Could not keep these edits."), 400
        return jsonify(ok=True)

    @app.post("/convert/edit/<doc_id>/save")
    def pdf_editor_save(doc_id):
        folder = editor_workspace(doc_id)
        payload = request.get_json(silent=True) or {}
        name = download_stem(payload.get("name") or json.loads((folder / "meta.json").read_text())["name"])
        try:
            data = pdf_editor.build_pdf(folder, payload.get("state"))
        except converters.ConversionError as error:
            return jsonify(error=str(error)), 400
        if payload.get("target") == "files":
            # Save a copy into the shared files, next to everything else, without overwriting.
            target = root / f"{name}-edited.pdf"
            counter = 2
            while target.exists():
                target = root / f"{name}-edited ({counter}).pdf"
                counter += 1
            target.write_bytes(data)
            file_store.claim(target.name, g.user["id"], "public")
            return jsonify(saved=target.name, url=url_for("index"))
        return send_file(
            io.BytesIO(data),
            as_attachment=True,
            download_name=f"{name}-edited.pdf",
            mimetype="application/pdf",
        )

    @app.errorhandler(413)
    def file_too_large(_error):
        return "Upload exceeds the 5 GB limit.", 413

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)