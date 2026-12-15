import os
import requests
import logging
import csv
import io
import asyncio
from datetime import datetime
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import signal
import sys
import time
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

# Импортируем коллекцию чёрных анекдотов из соседнего модуля
# (~80 анекдотов — один на день, выбирается по дню года)
from quotes import DARK_JOKES

# ========== ПРОСТОЙ HTTP СЕРВЕР ДЛЯ RENDER PING ==========
class HealthHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        """Для UptimeRobot (бесплатный план)"""
        self.send_response(200)
        self.send_header('Content-type', 'text/plain')
        self.end_headers()

    def do_GET(self):
        """Для ручной проверки в браузере"""
        self.send_response(200)
        self.send_header('Content-type', 'text/plain')
        self.end_headers()
        self.wfile.write('OK Bot'.encode('utf-8'))

    def log_message(self, format, *args):
        pass  # Отключаем логи запросов


def run_health_server():
    """Запускает HTTP сервер для health checks"""
    port = int(os.environ.get('PORT', 10000))
    server = HTTPServer(('0.0.0.0', port), HealthHandler)
    print(f"✅ Health server started on port {port}")
    server.serve_forever()


# Запускаем health server в отдельном потоке
health_thread = threading.Thread(target=run_health_server, daemon=True)
health_thread.start()

# ========== НАСТРОЙКИ БОТА ==========
# Источник данных: Платёжный ЩИТ (platshield.com).
# Раньше использовали Google Sheets, но таблица закрыта — теперь берём JSON с сайта.
PLATSHIELD_API = "https://platshield.com/sheet-data.php"

# Slug формируется как p2p-drops-<месяц-транслитом>-<год>,
# например: p2p-drops-dekabr-2026, p2p-drops-noyabr-2026
RU_MONTHS_TRANSLIT = {
    1: "yanvar", 2: "fevral", 3: "mart", 4: "aprel",
    5: "may", 6: "iyun", 7: "iyul", 8: "avgust",
    9: "sentyabr", 10: "oktyabr", 11: "noyabr", 12: "dekabr",
}

# Маппинг имён вкладок в API platshield → внутренний ключ листа.
# В JSON-ответе API приходят 3 вкладки: «Номера СБП», «Номера карт», «Шопы».
# Нам нужны первые две.
PLATSHIELD_TABS = {
    "Номера СБП": "Список_номеров_СБП",
    "Номера карт": "Список_карт_номиналов",
}

# Красивые имена для отображения в xlsx (без подчёркиваний, с пробелами)
SHEET_DISPLAY_NAMES = {
    "Список_карт_номиналов": "Список карт номиналов",
    "Список_номеров_СБП": "Список номеров СБП",
}

# Эталонные столбцы для каждого листа (по базовому имени, без месяца).
# При сборке xlsx заголовок CSV будет заменён на эти имена,
# а число колонок в каждой строке приведено к эталону:
#   - лишние колонки обрезаются
#   - недостающие дополняются пустыми строками
EXPECTED_COLUMNS = {
    "Список карт номиналов": [
        "Дата",
        "Карта",
        "Название Казино",
        "Зеркало (URL)",
        "Платежная система (URL)",
        "ФИО",
        "Название банка",
    ],
    "Список номеров СБП": [
        "Дата",
        "Номер СБП",
        "Название Казино",
        "Зеркало (URL)",
        "Платежная система (URL)",
        "ФИО",
        "Название банка",
        "Доп. инфо",
    ],
}

# Замены значений ячеек в xlsx по имени столбца.
# Если ячейка содержит любой из keywords (case-insensitive substring) —
# вся ячейка заменяется на replacement.
# Применяется ТОЛЬКО к xlsx; оригинальные CSV не модифицируются.
COLUMN_REPLACEMENTS = {
    "Название банка": [
        {"keywords": ["сбер", "sber"], "replacement": "ПАО Сбербанк"},
    ],
}

# Русские названия месяцев (явный словарь — не зависит от системной локали Render)
RU_MONTHS = {
    1: "Январь", 2: "Февраль", 3: "Март", 4: "Апрель",
    5: "Май", 6: "Июнь", 7: "Июль", 8: "Август",
    9: "Сентябрь", 10: "Октябрь", 11: "Ноябрь", 12: "Декабрь"
}

# ========== ЦИТАТЫ ДНЯ (ДЖЕЙСОН СТЭТХЕМ) ==========
# Коллекция цитат вынесена в отдельный модуль quotes.py — 366 штук на каждый день года.
# Цитата выбирается детерминированно по дню года (1-366),
# поэтому одна цитата действует весь день, а завтра сменится следующей.


def get_daily_quote() -> str:
    """
    Возвращает чёрный анекдот дня.
    Выбор по дню года — один анекдот на весь день, завтра (00:00) сменится.
    """
    today = datetime.now()
    # Номер дня в году: 1 января = 1, 31 декабря = 365 (или 366 в високосный год)
    day_of_year = today.timetuple().tm_yday
    # Берём по модулю длины списка, чтобы не вылететь за пределы
    # (хотя 366 цитат покрывают весь год, включая високосный)
    index = day_of_year % len(DARK_JOKES)
    return DARK_JOKES[index]


def get_current_month_name() -> str:
    """Возвращает название текущего месяца по-русски (с заглавной буквы)."""
    return RU_MONTHS.get(datetime.now().month, "Неизвестно")


def get_sheet_display_name(sheet_key: str, month_name: str = None) -> str:
    """
    Формирует отображаемое имя листа с текущим месяцем.
    Например: 'Список карт номиналов.Октябрь'
    """
    base = SHEET_DISPLAY_NAMES.get(sheet_key, sheet_key.replace("_", " "))
    if month_name:
        return f"{base}.{month_name}"
    return base


def get_platshield_slug(month_num: int, year: int) -> str:
    """
    Формирует slug для API platshield.com.
    Например: (12, 2026) → 'p2p-drops-dekabr-2026'
    """
    month_translit = RU_MONTHS_TRANSLIT.get(month_num, "unknown")
    return f"p2p-drops-{month_translit}-{year}"


def fetch_platshield_data(month_num: int, year: int, month_name: str) -> tuple:
    """
    Скачивает данные с platshield.com.

    :param month_num: номер месяца (1-12)
    :param year: год (4 цифры)
    :param month_name: русское название месяца — для формирования имён листов
    :return: (sheets_data, errors)
        sheets_data: {display_name_with_month: rows} — словарь с уже распарсенными rows (list of lists)
        errors: список строк с описанием ошибок
    """
    slug = get_platshield_slug(month_num, year)
    url = f"{PLATSHIELD_API}?sheet={slug}"
    logger.info(f"Запрос к platshield.com: {url}")

    try:
        # Timeout: 15 сек на соединение, 30 сек на чтение ответа.
        # Если platshield тормозит — бот быстро сдастся, а не зависнет на минуту.
        response = requests.get(
            url,
            timeout=(15, 30),
            headers={"User-Agent": "SHIELD-Bot/1.0"},
        )
        response.raise_for_status()
        # Проверяем Content-Type — иногда platshield отдаёт HTML с ошибкой
        content_type = response.headers.get("Content-Type", "")
        if "json" not in content_type.lower():
            logger.error(
                f"Platshield отдал не JSON (Content-Type: {content_type}). "
                f"Первые 200 символов: {response.text[:200]}"
            )
            return {}, [f"Не JSON ответ (Content-Type: {content_type})"]
        data = response.json()
    except requests.Timeout:
        logger.error("Таймаут при запросе к platshield.com (>30 сек)")
        return {}, ["Таймаут platshield.com (>30 сек)"]
    except requests.RequestException as e:
        logger.error(f"Сетевая ошибка platshield.com: {e}")
        return {}, [f"Сетевая ошибка: {str(e)[:120]}"]
    except Exception as e:
        logger.error(f"Неожиданная ошибка запроса к platshield.com: {e}")
        return {}, [f"API запрос: {str(e)[:120]}"]

    if not data or not isinstance(data, dict) or "sheets" not in data:
        logger.error(f"Неверный формат ответа: {str(data)[:200]}")
        return {}, ["Неверный формат ответа API"]

    sheets_data = {}
    for tab in data.get("sheets", []):
        tab_name = tab.get("name", "")
        if tab_name not in PLATSHIELD_TABS:
            logger.info(f"Пропускаем вкладку '{tab_name}' (не в PLATSHIELD_TABS)")
            continue

        sheet_key = PLATSHIELD_TABS[tab_name]
        display_name = get_sheet_display_name(sheet_key, month_name)
        rows = tab.get("data", [])

        # Фильтруем полностью пустые строки (как делали раньше в parse_csv)
        filtered_rows = [
            [str(cell).strip() if cell is not None else "" for cell in row]
            for row in rows
            if any(cell and str(cell).strip() for cell in row)
        ]
        sheets_data[display_name] = filtered_rows
        logger.info(
            f"Скачана вкладка '{tab_name}' → '{display_name}': {len(filtered_rows)} строк"
        )

    return sheets_data, []


def rows_to_csv_bytes(rows: list) -> bytes:
    """
    Сериализует rows (list of lists) в CSV-байты (UTF-8 с BOM).
    Нужно для отправки «оригинальных CSV» — теперь это сгенерированный CSV
    из данных platshield, а не из Google Sheets.
    """
    output = io.StringIO()
    writer = csv.writer(output)
    for row in rows:
        writer.writerow(row)
    return output.getvalue().encode("utf-8-sig")


# Токен из переменных окружения Render
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

# Логирование
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ========== СТИЛИЗАЦИЯ XLSX (СТИЛЬ "ЩИТ") ==========
# Тёмно-зелёный хедер с белым жирным шрифтом
HEADER_FILL = PatternFill(start_color="FF1B5E20", end_color="FF1B5E20", fill_type="solid")
HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFFFF")
HEADER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)

# Обычные ячейки
CELL_FONT = Font(name="Calibri", size=11)
CELL_ALIGN = Alignment(vertical="center", wrap_text=False)
CELL_FILL_ALT = PatternFill(start_color="FFF1F8E9", end_color="FFF1F8E9", fill_type="solid")  # светло-зелёный для чётных строк

# Тонкая серая рамка
THIN_BORDER = Border(
    left=Side(style="thin", color="FFCCCCCC"),
    right=Side(style="thin", color="FFCCCCCC"),
    top=Side(style="thin", color="FFCCCCCC"),
    bottom=Side(style="thin", color="FFCCCCCC"),
)

# Максимальная ширина колонки (в символах)
MAX_COL_WIDTH = 60
MIN_COL_WIDTH = 10


def sanitize_sheet_name(name: str) -> str:
    """Приводит имя листа к требованиям Excel: ≤31 символ, без : \\ / ? * [ ]"""
    for ch in ":\\/?*[]":
        name = name.replace(ch, "_")
    return name[:31]


def get_base_display_name(sheet_name: str) -> str:
    """
    Возвращает базовое имя листа без суффикса месяца.
    'Список карт номиналов.Октябрь' → 'Список карт номиналов'
    Если совпадения нет — возвращает исходное имя как есть.
    """
    if sheet_name in EXPECTED_COLUMNS:
        return sheet_name
    if "." in sheet_name:
        base = sheet_name.rsplit(".", 1)[0]
        if base in EXPECTED_COLUMNS:
            return base
    return sheet_name


def normalize_row_to_expected(row: list, expected_columns: list) -> list:
    """
    Подгоняет строку данных под ожидаемое число колонок:
    - если в row больше значений — лишние обрезаются
    - если меньше — дополняется пустыми строками
    """
    expected_count = len(expected_columns)
    if len(row) >= expected_count:
        return row[:expected_count]
    return row + [""] * (expected_count - len(row))


def apply_expected_columns(rows: list, sheet_name: str) -> tuple:
    """
    Если для листа заданы эталонные столбцы — заменяет заголовок CSV на эталонный
    и приводит все строки данных к ожидаемому числу колонок.

    :param rows: строки CSV (первая строка — заголовок)
    :param sheet_name: имя листа (с месяцем или без)
    :return: (новые_строки, базовое_имя) — для логирования
    """
    base_name = get_base_display_name(sheet_name)
    expected_cols = EXPECTED_COLUMNS.get(base_name)
    if not expected_cols:
        return rows, base_name

    if not rows:
        # Нет данных, но есть эталонный заголовок — выведем только его
        return [list(expected_cols)], base_name

    data_rows = rows[1:]  # без старого заголовка
    new_rows = [list(expected_cols)] + [
        normalize_row_to_expected(r, expected_cols) for r in data_rows
    ]
    return new_rows, base_name


def apply_column_replacements(rows: list) -> int:
    """
    Применяет замены значений ячеек по правилам COLUMN_REPLACEMENTS.
    Работает по имени столбца (из заголовка), поэтому универсальна для всех листов.

    :param rows: строки CSV (первая строка — заголовок)
    :return: количество заменённых ячеек
    """
    if not rows or len(rows) < 2:
        return 0

    header = rows[0]
    replacements_count = 0

    # Собираем индексы колонок, к которым применимы правила
    applicable_cols = []
    for col_idx, col_name in enumerate(header):
        if col_name and col_name in COLUMN_REPLACEMENTS:
            applicable_cols.append((col_idx, COLUMN_REPLACEMENTS[col_name]))

    if not applicable_cols:
        return 0

    for row in rows[1:]:
        for col_idx, rules in applicable_cols:
            if col_idx >= len(row):
                continue
            val = row[col_idx]
            if not val or not isinstance(val, str):
                continue
            val_lower = val.lower()
            for rule in rules:
                if any(kw.lower() in val_lower for kw in rule["keywords"]):
                    row[col_idx] = rule["replacement"]
                    replacements_count += 1
                    break  # одно правило уже сработало
    return replacements_count


def parse_csv(content: bytes):
    """
    Парсит CSV из байтов в список строк.
    Удаляет полностью пустые строки и обрезает лишние пробелы в ячейках.
    """
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    rows = []
    for row in reader:
        # Пропускаем полностью пустые строки (все ячейки пустые или только пробелы)
        if not any(cell and cell.strip() for cell in row):
            continue
        # Чистим каждую ячейку: убираем лишние пробелы по краям
        cleaned = [cell.strip() if isinstance(cell, str) else cell for cell in row]
        rows.append(cleaned)
    return rows


def build_xlsx(sheets_data: dict) -> bytes:
    """
    Собирает один xlsx-файл из данных.

    :param sheets_data: {sheet_name: rows} — rows уже list of lists
                        (как отдаёт fetch_platshield_data)
    :return: xlsx-файл в виде байтов
    """
    wb = Workbook()
    # Удаляем дефолтный лист, который openpyxl создаёт автоматически
    wb.remove(wb.active)

    for sheet_name, rows in sheets_data.items():
        # rows уже приходят распарсенными из fetch_platshield_data — parse_csv не нужен
        # Но на всякий случай копируем, чтобы не мутировать исходный список
        rows = [list(row) for row in rows]
        ws = wb.create_sheet(title=sanitize_sheet_name(sheet_name))

        # Если для этого листа заданы эталонные столбцы — заменяем заголовок
        # на эталонный и приводим число колонок в каждой строке к эталону
        rows, base_name = apply_expected_columns(rows, sheet_name)
        if base_name in EXPECTED_COLUMNS:
            logger.info(
                f"Лист '{sheet_name}': применены эталонные столбцы "
                f"({len(EXPECTED_COLUMNS[base_name])} шт.), "
                f"строк данных: {max(len(rows) - 1, 0)}"
            )

        # Применяем замены значений ячеек по правилам COLUMN_REPLACEMENTS
        # (только в xlsx; оригинальные CSV не трогаются)
        replacements = apply_column_replacements(rows)
        if replacements > 0:
            logger.info(f"Лист '{sheet_name}': заменено {replacements} ячеек по COLUMN_REPLACEMENTS")

        if not rows:
            ws["A1"] = "Нет данных"
            ws.column_dimensions["A"].width = MIN_COL_WIDTH
            continue

        # Записываем данные
        for r_idx, row in enumerate(rows, start=1):
            for c_idx, value in enumerate(row, start=1):
                # ВСЕ ячейки сохраняем как текст — чтобы не терялись ведущие нули у
                # номеров карт/СБП, большие числа не превращались в 1.23E+18, и т.д.
                cell = ws.cell(row=r_idx, column=c_idx, value=value)
                cell.number_format = "@"  # текстовый формат
                cell.border = THIN_BORDER
                if r_idx == 1:
                    # Заголовок колонки
                    cell.fill = HEADER_FILL
                    cell.font = HEADER_FONT
                    cell.alignment = HEADER_ALIGN
                else:
                    cell.font = CELL_FONT
                    cell.alignment = CELL_ALIGN
                    # Чередование строк для читаемости (зебра)
                    if r_idx % 2 == 0:
                        cell.fill = CELL_FILL_ALT

        # Авто-ширина колонок (учитываем, что кириллица шире латиницы)
        max_col = ws.max_column
        max_row = ws.max_row
        for col_idx in range(1, max_col + 1):
            col_letter = get_column_letter(col_idx)
            max_length = 0
            for row_idx in range(1, min(max_row, 200) + 1):  # ограничиваем 200 строками для скорости
                cell = ws.cell(row=row_idx, column=col_idx)
                if cell.value is not None:
                    v = str(cell.value)
                    # Кириллица и др. не-ASCII = 1.1, латиница = 1
                    length = sum(1.1 if ord(c) > 127 else 1 for c in v)
                    if length > max_length:
                        max_length = length
            ws.column_dimensions[col_letter].width = min(max(max_length + 2, MIN_COL_WIDTH), MAX_COL_WIDTH)

        # Заморозка первой строки
        ws.freeze_panes = "A2"

        # Авто-фильтр по заголовкам
        try:
            ws.auto_filter.ref = f"A1:{get_column_letter(max_col)}{max_row}"
        except Exception as e:
            logger.warning(f"Не удалось установить авто-фильтр для листа {sheet_name}: {e}")

    # Если ни одного листа не создалось — добавим пустой
    if not wb.sheetnames:
        ws = wb.create_sheet(title="Пусто")
        ws["A1"] = "Нет данных"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ========== МОНИТОРИНГ РЕСУРСОВ ==========
def check_resources():
    """Проверка использования памяти"""
    try:
        import psutil
        process = psutil.Process()
        memory_mb = process.memory_info().rss / 1024 / 1024
        if memory_mb > 400:  # Близко к лимиту 512MB
            logger.warning(f"⚠️ Высокое использование памяти: {memory_mb:.1f}MB")
            return False
        return True
    except:
        return True  # Если не удалось проверить, продолжаем работу


def resource_monitor():
    """Фоновая проверка ресурсов каждые 30 минут"""
    while True:
        time.sleep(1800)  # 30 минут
        if not check_resources():
            logger.error("🔄 Превышение лимита памяти, перезапуск...")
            os._exit(1)  # Принудительный перезапуск


# ========== АВТОПЕРЕЗАПУСК ЧЕРЕЗ 48 ЧАСОВ ==========
def auto_restart_timer():
    """Принудительный перезапуск каждые 48 часов"""
    time.sleep(172800)  # 48 часов = 2 дня
    logger.info("⏰ Время планового перезапуска (48 часов)")
    print("=" * 60)
    print("🔄 Плановый перезапуск для предотвращения падений")
    print("=" * 60)
    os._exit(0)


# ========== ФУНКЦИИ БОТА ==========
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /start"""
    user = update.effective_user
    await update.message.reply_text(
        f"👋 Привет {user.first_name}!\n"
        f"Я бот для выгрузки данных из Платежного Щита.\n\n"
        f"Используй /download чтобы получить сводный xlsx-файл + исходные CSV."
    )
    logger.info(f"Пользователь {user.id} запустил бота")


async def download_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /download - сразу скачивает и присылает xlsx + CSV без кнопки"""
    user = update.effective_user
    logger.info(f"Пользователь {user.id} запросил /download")
    start_time = time.time()

    try:
        # Определяем текущий месяц и год для имён листов и slug'а
        now = datetime.now()
        month_name = get_current_month_name()
        year_str = now.strftime("%Y")
        logger.info(f"Текущий месяц: {month_name} {year_str}")

        # ОДНО информационное сообщение отправляем ПЕРВЫМ ДЕЛОМ,
        # ещё до любых сетевых операций — пользователь видит что бот жив
        try:
            quote = get_daily_quote()
            await update.message.reply_text(
                f"⏳ Формирую сводный xlsx и исходные CSV...\n\n"
                f"🎭 Анекдот дня:\n_{quote}_"
            )
            logger.info(f"Цитата отправлена ({time.time() - start_time:.1f} сек)")
        except Exception as e:
            logger.error(f"Не удалось отправить цитату: {e}")

        # Скачиваем данные с platshield.com — сразу получаем готовые rows
        sheets_data, errors = fetch_platshield_data(
            month_num=now.month,
            year=now.year,
            month_name=month_name,
        )
        logger.info(f"Данные скачаны за {time.time() - start_time:.1f} сек")

        if not sheets_data:
            await update.message.reply_text(
                "❌ Не удалось скачать данные с platshield.com\n"
                f"Ошибка: {errors[0] if errors else 'нет данных'}\n\n"
                "Проверьте, что лист за текущий месяц существует."
            )
            return

        # Собираем один общий xlsx
        try:
            xlsx_bytes = build_xlsx(sheets_data)
            logger.info(f"XLSX собран за {time.time() - start_time:.1f} сек, размер: {len(xlsx_bytes)} байт")
        except Exception as e:
            logger.error(f"Ошибка сборки xlsx: {e}", exc_info=True)
            await update.message.reply_text(f"❌ Ошибка при сборке xlsx: {str(e)[:100]}")
            return

        # Файл всегда называется pls.xlsx (имя фиксированное, без даты)
        filename = "pls.xlsx"

        # Подсчёт строк в каждом листе для отчёта
        sheet_stats = []
        for name, rows in sheets_data.items():
            sheet_stats.append(f"• {name}: {len(rows)} строк")

        caption = (
            f"🛡️ SHIELD — {month_name} {year_str}\n\n"
            + "\n".join(sheet_stats)
        )
        if errors:
            caption += f"\n\n⚠️ Ошибки: {len(errors)}"

        await context.bot.send_document(
            chat_id=update.effective_chat.id,
            document=xlsx_bytes,
            filename=filename,
            caption=caption,
            # Запрещаем Telegram распознавать тип файла и показывать preview
            disable_content_type_detection=True,
        )
        logger.info(f"XLSX отправлен за {time.time() - start_time:.1f} сек")

        # Дополнительно отправляем CSV-файлы по каждому листу отдельно.
        # CSV генерируется из тех же rows, что и xlsx (без замен банков).
        for display_name, rows in sheets_data.items():
            csv_filename = f"{display_name}.csv"
            try:
                csv_bytes = rows_to_csv_bytes(rows)
                # Небольшая пауза между отправками — чтобы Telegram не пытался
                # сгруппировать файлы в альбом и не открывал панель предпросмотра
                await asyncio.sleep(0.5)
                await context.bot.send_document(
                    chat_id=update.effective_chat.id,
                    document=csv_bytes,
                    filename=csv_filename,
                    disable_content_type_detection=True,
                )
                logger.info(f"CSV отправлен: {csv_filename} ({len(csv_bytes)} байт)")
            except Exception as e:
                logger.error(f"Ошибка отправки CSV {csv_filename}: {e}")
                await update.message.reply_text(f"❌ Не удалось отправить {csv_filename}")

        logger.info(f"Завершено для пользователя {user.id}, общее время: {time.time() - start_time:.1f} сек")

    except Exception as e:
        # Любая непредвиденная ошибка — отправляем пользователю, чтобы не молчал
        logger.error(f"Критическая ошибка в download_command: {e}", exc_info=True)
        try:
            await update.message.reply_text(
                f"❌ Произошла ошибка при обработке /download:\n{str(e)[:200]}\n\n"
                f"Попробуйте позже или обратитесь к администратору."
            )
        except Exception:
            pass  # если даже это не отправилось — ничего не поделаешь


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /help"""
    await update.message.reply_text(
        "📚 Доступные команды:\n"
        "/start - Начать работу\n"
        "/download - Получить сводный xlsx + исходные CSV\n"
        "/status - Проверка состояния\n"
        "/help - Справка"
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /status - проверка работы бота"""
    import psutil
    import os
    process = psutil.Process(os.getpid())
    memory_mb = process.memory_info().rss / 1024 / 1024
    uptime = time.time() - process.create_time()
    hours = int(uptime // 3600)
    minutes = int((uptime % 3600) // 60)
    await update.message.reply_text(
        f"📊 Статус бота:\n"
        f"• Работает: {hours}ч {minutes}м\n"
        f"• Память: {memory_mb:.1f} MB\n"
        f"• Состояние: ✅ Активен\n"
        f"• Перезапуск через: {max(48-hours, 0)}ч {max(59-minutes, 0)}м"
    )


async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик ошибок"""
    logger.error(f"Ошибка: {context.error}")
    if update and update.effective_user:
        await context.bot.send_message(
            chat_id=update.effective_user.id,
            text="❌ Произошла ошибка. Попробуйте позже."
        )


# ========== ЗАПУСК БОТА С ЗАЩИТОЙ ==========
def main():
    """
    Основная функция запуска бота.
    python-telegram-bot v20 сам управляет event loop'ом —
    внешний while True с os._exit() ломает loop и вызывает «Event loop is closed».
    Поэтому убираем бесконечный цикл перезапуска: PTB сам обработает ошибки.
    Для перезапуска по таймеру используем stop_signals — PTB корректно завершит loop.
    """
    # Логируем старт
    start_time = datetime.now()
    logger.info(f"🚀 Бот запущается: {start_time}")
    print("=" * 60)
    print("🛡️  Защищенный бот запущен")
    print(f"📅 Старт: {start_time}")
    print("⏰ Автоперезапуск через 48 часов (через stop_signals)")
    print("📊 Мониторинг памяти каждые 30 минут")
    print("📥 Источник данных: platshield.com (JSON API)")
    print("=" * 60)

    # Проверка токена
    if not TOKEN:
        logger.error("❌ TELEGRAM_BOT_TOKEN не установлен!")
        print("ОШИБКА: Добавьте TELEGRAM_BOT_TOKEN в Environment Variables на Render!")
        return

    # Запускаем мониторинг ресурсов (фоновый поток)
    monitor_thread = threading.Thread(target=resource_monitor, daemon=True)
    monitor_thread.start()

    # Запускаем таймер автоперезапуска (фоновый поток)
    restart_thread = threading.Thread(target=auto_restart_timer, daemon=True)
    restart_thread.start()

    # Создаем приложение
    application = Application.builder().token(TOKEN).build()

    # Регистрируем обработчики
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("download", download_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status_command))

    # Обработчик ошибок
    application.add_error_handler(error_handler)

    # Запускаем бота.
    # run_polling() сам создаёт и закрывает event loop, сам обрабатывает SIGINT/SIGTERM.
    # Никакого внешнего while True — это ломает asyncio loop в PTB v20.
    logger.info("🤖 Бот запущен и ожидает сообщений...")
    try:
        application.run_polling(
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,  # не обрабатываем апдейты, накопленные пока бот был офлайн
        )
    except Exception as e:
        logger.error(f"Критическая ошибка в run_polling: {e}", exc_info=True)
        # Не делаем os._exit() — даём PTB корректно закрыть loop
        raise


if __name__ == "__main__":
    # Без while True! PTB v20 сам управляет event loop и перезапуском.
    # Если бот упадёт — Render сам перезапустит контейнер (по health check).
    try:
        main()
    except KeyboardInterrupt:
        print("\n👋 Завершение работы...")
    except Exception as e:
        print(f"💥 Критическая ошибка: {e}")
        # Выходим с ненулевым кодом — Render перезапустит контейнер
        sys.exit(1)
