import os
import requests
import logging
import csv
import io
import sys
import time
import threading
import signal
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from quotes import DARK_JOKES

logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO)
logger = logging.getLogger(__name__)

PLATSHIELD_API = "https://platshield.com/sheet-data.php"
RU_MONTHS = {1:"Январь",2:"Февраль",3:"Март",4:"Апрель",5:"Май",6:"Июнь",7:"Июль",8:"Август",9:"Сентябрь",10:"Октябрь",11:"Ноябрь",12:"Декабрь"}
RU_MONTHS_TRANSLIT = {1:"yanvar",2:"fevral",3:"mart",4:"aprel",5:"may",6:"iyun",7:"iyul",8:"avgust",9:"sentyabr",10:"oktyabr",11:"noyabr",12:"dekabr"}
PLATSHIELD_TABS = {"Номера СБП":"Список_номеров_СБП","Номера карт":"Список_карт_номиналов"}
SHEET_DISPLAY_NAMES = {"Список_карт_номиналов":"Список карт номиналов","Список_номеров_СБП":"Список номеров СБП"}
EXPECTED_COLUMNS = {
    "Список карт номиналов":["Дата","Карта","Название Казино","Зеркало (URL)","Платежная система (URL)","ФИО","Название банка"],
    "Список номеров СБП":["Дата","Номер СБП","Название Казино","Зеркало (URL)","Платежная система (URL)","ФИО","Название банка","Доп. инфо"],
}
COLUMN_REPLACEMENTS = {"Название банка":[{"keywords":["сбер","sber"],"replacement":"ПАО Сбербанк"}]}

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN","")

HEADER_FILL = PatternFill(start_color="FF1B5E20",end_color="FF1B5E20",fill_type="solid")
HEADER_FONT = Font(name="Calibri",size=11,bold=True,color="FFFFFFFF")
HEADER_ALIGN = Alignment(horizontal="center",vertical="center",wrap_text=True)
CELL_FONT = Font(name="Calibri",size=11)
CELL_ALIGN = Alignment(vertical="center",wrap_text=False)
CELL_FILL_ALT = PatternFill(start_color="FFF1F8E9",end_color="FFF1F8E9",fill_type="solid")
THIN_BORDER = Border(left=Side(style="thin",color="FFCCCCCC"),right=Side(style="thin",color="FFCCCCCC"),top=Side(style="thin",color="FFCCCCCC"),bottom=Side(style="thin",color="FFCCCCCC"))
MAX_COL_WIDTH = 60
MIN_COL_WIDTH = 10


class HealthHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.send_header('Content-type','text/plain')
        self.end_headers()
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-type','text/plain')
        self.end_headers()
        self.wfile.write('OK Bot'.encode('utf-8'))
    def log_message(self, format, *args): pass


def run_health_server():
    port = int(os.environ.get('PORT',10000))
    print(f"✅ Health server started on port {port}")
    HTTPServer(('0.0.0.0',port),HealthHandler).serve_forever()


threading.Thread(target=run_health_server,daemon=True).start()


def get_daily_quote():
    day_of_year = datetime.now().timetuple().tm_yday
    return DARK_JOKES[day_of_year % len(DARK_JOKES)]


def get_current_month_name():
    return RU_MONTHS.get(datetime.now().month,"Неизвестно")


def get_sheet_display_name(sheet_key, month_name=None):
    base = SHEET_DISPLAY_NAMES.get(sheet_key, sheet_key.replace("_"," "))
    return f"{base}.{month_name}" if month_name else base


def get_platshield_slug(month_num, year):
    return f"p2p-drops-{RU_MONTHS_TRANSLIT.get(month_num,'unknown')}-{year}"


def fetch_platshield_data(month_num, year, month_name):
    slug = get_platshield_slug(month_num, year)
    url = f"{PLATSHIELD_API}?sheet={slug}"
    logger.info(f"Запрос к platshield.com: {url}")
    try:
        response = requests.get(url, timeout=(15,30), headers={"User-Agent":"SHIELD-Bot/1.0"})
        response.raise_for_status()
        data = response.json()
    except requests.Timeout:
        logger.error("Таймаут при запросе к platshield.com")
        return {}, ["Таймаут platshield.com (>30 сек)"]
    except requests.RequestException as e:
        logger.error(f"Сетевая ошибка: {e}")
        return {}, [f"Сетевая ошибка: {str(e)[:120]}"]
    except Exception as e:
        logger.error(f"Неожиданная ошибка: {e}")
        return {}, [f"API запрос: {str(e)[:120]}"]
    if not data or not isinstance(data,dict) or "sheets" not in data:
        return {}, ["Неверный формат ответа API"]
    sheets_data = {}
    for tab in data.get("sheets",[]):
        tab_name = tab.get("name","")
        if tab_name not in PLATSHIELD_TABS:
            continue
        display_name = get_sheet_display_name(PLATSHIELD_TABS[tab_name], month_name)
        rows = tab.get("data",[])
        sheets_data[display_name] = [
            [str(c).strip() if c is not None else "" for c in r]
            for r in rows if any(c and str(c).strip() for c in r)
        ]
        logger.info(f"Скачана вкладка '{tab_name}' → '{display_name}': {len(sheets_data[display_name])} строк")
    return sheets_data, []


def parse_csv(content):
    text = content.decode("utf-8-sig", errors="replace")
    rows = []
    for row in csv.reader(io.StringIO(text)):
        if not any(c and c.strip() for c in row):
            continue
        rows.append([c.strip() if isinstance(c,str) else c for c in row])
    return rows


def sanitize_sheet_name(name):
    for ch in ":\\/?*[]":
        name = name.replace(ch,"_")
    return name[:31]


def get_base_display_name(sheet_name):
    if sheet_name in EXPECTED_COLUMNS:
        return sheet_name
    if "." in sheet_name:
        base = sheet_name.rsplit(".",1)[0]
        if base in EXPECTED_COLUMNS:
            return base
    return sheet_name


def normalize_row(row, expected):
    return row[:len(expected)] if len(row) >= len(expected) else row + [""]*(len(expected)-len(row))


def apply_expected_columns(rows, sheet_name):
    base_name = get_base_display_name(sheet_name)
    expected = EXPECTED_COLUMNS.get(base_name)
    if not expected:
        return rows, base_name
    if not rows:
        return [list(expected)], base_name
    return [list(expected)] + [normalize_row(r, expected) for r in rows[1:]], base_name


def apply_column_replacements(rows):
    if not rows or len(rows) < 2:
        return 0
    applicable = [(i, COLUMN_REPLACEMENTS[c]) for i, c in enumerate(rows[0]) if c in COLUMN_REPLACEMENTS]
    if not applicable:
        return 0
    count = 0
    for row in rows[1:]:
        for idx, rules in applicable:
            if idx >= len(row):
                continue
            val = row[idx]
            if not val or not isinstance(val, str):
                continue
            val_lower = val.lower()
            for rule in rules:
                if any(kw.lower() in val_lower for kw in rule["keywords"]):
                    row[idx] = rule["replacement"]
                    count += 1
                    break
    return count


def build_xlsx(sheets_data):
    wb = Workbook()
    wb.remove(wb.active)
    for sheet_name, rows in sheets_data.items():
        rows = [list(r) for r in rows]
        ws = wb.create_sheet(title=sanitize_sheet_name(sheet_name))
        rows, base_name = apply_expected_columns(rows, sheet_name)
        if base_name in EXPECTED_COLUMNS:
            logger.info(f"Лист '{sheet_name}': эталонные столбцы ({len(EXPECTED_COLUMNS[base_name])} шт.), строк: {max(len(rows)-1,0)}")
        replacements = apply_column_replacements(rows)
        if replacements > 0:
            logger.info(f"Лист '{sheet_name}': заменено {replacements} ячеек")
        if not rows:
            ws["A1"] = "Нет данных"
            ws.column_dimensions["A"].width = MIN_COL_WIDTH
            continue
        for r_idx, row in enumerate(rows, start=1):
            for c_idx, value in enumerate(row, start=1):
                cell = ws.cell(row=r_idx, column=c_idx, value=value)
                cell.number_format = "@"
                cell.border = THIN_BORDER
                if r_idx == 1:
                    cell.fill = HEADER_FILL
                    cell.font = HEADER_FONT
                    cell.alignment = HEADER_ALIGN
                else:
                    cell.font = CELL_FONT
                    cell.alignment = CELL_ALIGN
                    if r_idx % 2 == 0:
                        cell.fill = CELL_FILL_ALT
        max_col = ws.max_column
        max_row = ws.max_row
        for col_idx in range(1, max_col+1):
            col_letter = get_column_letter(col_idx)
            max_len = 0
            for row_idx in range(1, min(max_row,200)+1):
                v = ws.cell(row=row_idx, column=col_idx).value
                if v is not None:
                    length = sum(1.1 if ord(c) > 127 else 1 for c in str(v))
                    if length > max_len:
                        max_len = length
            ws.column_dimensions[col_letter].width = min(max(max_len+2, MIN_COL_WIDTH), MAX_COL_WIDTH)
        ws.freeze_panes = "A2"
        try:
            ws.auto_filter.ref = f"A1:{get_column_letter(max_col)}{max_row}"
        except Exception as e:
            logger.warning(f"Не удалось установить авто-фильтр: {e}")
    if not wb.sheetnames:
        ws = wb.create_sheet(title="Пусто")
        ws["A1"] = "Нет данных"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def check_resources():
    try:
        import psutil
        process = psutil.Process()
        memory_mb = process.memory_info().rss / 1024 / 1024
        if memory_mb > 400:
            logger.warning(f"⚠️ Высокое использование памяти: {memory_mb:.1f}MB")
            return False
        return True
    except:
        return True


def resource_monitor():
    while True:
        time.sleep(1800)
        if not check_resources():
            logger.error("🔄 Превышение лимита памяти, перезапуск...")
            os._exit(1)


def auto_restart_timer():
    time.sleep(172800)
    logger.info("⏰ Время планового перезапуска (48 часов)")
    os._exit(0)


async def start(update, context):
    user = update.effective_user
    await update.message.reply_text(
        f"👋 Привет {user.first_name}!\n"
        f"Я бот для выгрузки данных из Платежного Щита.\n\n"
        f"Используй /download чтобы получить сводный xlsx-файл."
    )
    logger.info(f"Пользователь {user.id} запустил бота")


async def download_command(update, context):
    user = update.effective_user
    logger.info(f"Пользователь {user.id} запросил /download")
    start_time = time.time()
    try:
        now = datetime.now()
        month_name = get_current_month_name()
        year_str = now.strftime("%Y")
        logger.info(f"Текущий месяц: {month_name} {year_str}")

        try:
            quote = get_daily_quote()
            await update.message.reply_text(
                f"⏳ Формирую сводный xlsx...\n\n"
                f"🎭 Анекдот дня:\n_{quote}_"
            )
            logger.info(f"Анекдот отправлен ({time.time() - start_time:.1f} сек)")
        except Exception as e:
            logger.error(f"Не удалось отправить анекдот: {e}")

        sheets_data, errors = fetch_platshield_data(now.month, now.year, month_name)
        logger.info(f"Данные скачаны за {time.time() - start_time:.1f} сек")

        if not sheets_data:
            await update.message.reply_text(
                "❌ Не удалось скачать данные с platshield.com\n"
                f"Ошибка: {errors[0] if errors else 'нет данных'}\n\n"
                "Проверьте, что лист за текущий месяц существует."
            )
            return

        try:
            xlsx_bytes = build_xlsx(sheets_data)
            logger.info(f"XLSX собран за {time.time() - start_time:.1f} сек, размер: {len(xlsx_bytes)} байт")
        except Exception as e:
            logger.error(f"Ошибка сборки xlsx: {e}", exc_info=True)
            await update.message.reply_text(f"❌ Ошибка при сборке xlsx: {str(e)[:100]}")
            return

        sheet_stats = [f"• {n}: {len(r)} строк" for n, r in sheets_data.items()]
        caption = f"🛡️ SHIELD — {month_name} {year_str}\n\n" + "\n".join(sheet_stats)
        if errors:
            caption += f"\n\n⚠️ Ошибки: {len(errors)}"

        await context.bot.send_document(
            chat_id=update.effective_chat.id,
            document=xlsx_bytes,
            filename="pls.xlsx",
            caption=caption,
            disable_content_type_detection=True,
        )
        logger.info(f"XLSX отправлен за {time.time() - start_time:.1f} сек")
        logger.info(f"Завершено для пользователя {user.id}, общее время: {time.time() - start_time:.1f} сек")

    except Exception as e:
        logger.error(f"Критическая ошибка в download_command: {e}", exc_info=True)
        try:
            await update.message.reply_text(
                f"❌ Произошла ошибка при обработке /download:\n{str(e)[:200]}\n\n"
                f"Попробуйте позже."
            )
        except Exception:
            pass


async def help_command(update, context):
    await update.message.reply_text(
        "📚 Доступные команды:\n"
        "/start - Начать работу\n"
        "/download - Получить сводный xlsx\n"
        "/status - Проверка состояния\n"
        "/help - Справка"
    )


async def status_command(update, context):
    import psutil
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
        f"• Перезапуск через: {max(48-hours,0)}ч {max(59-minutes,0)}м"
    )


async def error_handler(update, context):
    logger.error(f"Ошибка: {context.error}")
    if update and update.effective_user:
        try:
            await context.bot.send_message(
                chat_id=update.effective_user.id,
                text="❌ Произошла ошибка. Попробуйте позже."
            )
        except Exception:
            pass


def main():
    start_time = datetime.now()
    logger.info(f"🚀 Бот запущается: {start_time}")
    print("=" * 60)
    print("🛡️  Защищенный бот запущен")
    print(f"📅 Старт: {start_time}")
    print("⏰ Автоперезапуск через 48 часов")
    print("📊 Мониторинг памяти каждые 30 минут")
    print("📥 Источник данных: platshield.com (JSON API)")
    print("=" * 60)

    if not TOKEN:
        logger.error("❌ TELEGRAM_BOT_TOKEN не установлен!")
        print("ОШИБКА: Добавьте TELEGRAM_BOT_TOKEN в Environment Variables на Render!")
        return

    threading.Thread(target=resource_monitor, daemon=True).start()
    threading.Thread(target=auto_restart_timer, daemon=True).start()

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("download", download_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_error_handler(error_handler)
    logger.info("🤖 Бот запущен и ожидает сообщений...")
    try:
        app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)
    except Exception as e:
        logger.error(f"Критическая ошибка в run_polling: {e}", exc_info=True)
        raise


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n👋 Завершение работы...")
    except Exception as e:
        print(f"💥 Критическая ошибка: {e}")
        sys.exit(1)
