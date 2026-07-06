import os
import requests
import json
import time
import asyncio
import sqlite3
import logging
import shutil
from datetime import datetime
from telegram import Bot, Update
from telegram.ext import Application, CommandHandler, ContextTypes
from telegram.constants import ParseMode
from yt_dlp import YoutubeDL
from PIL import Image
from io import BytesIO

# Настройка логирования
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Конфигурация из переменных окружения
TOKEN = os.environ.get('TELEGRAM_TOKEN')
SOUNDCLOUD_CLIENT_ID = os.environ.get('SOUNDCLOUD_CLIENT_ID')
PORT = int(os.environ.get('PORT', 8080))
RAILWAY_ENVIRONMENT = os.environ.get('RAILWAY_ENVIRONMENT', False)

# Настройки для yt-dlp
YDL_OPTIONS = {
    'format': 'bestaudio/best',
    'postprocessors': [{
        'key': 'FFmpegExtractAudio',
        'preferredcodec': 'mp3',
        'preferredquality': '192',
    }],
    'outtmpl': '/tmp/%(title)s.%(ext)s',  # Используем /tmp для Railway
    'quiet': True,
    'no_warnings': True,
    'extract_flat': False,
}

# Инициализация базы данных
def init_db():
    # Railway использует эфемерную файловую систему
    db_path = '/tmp/soundcloud_bot.db'
    
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    
    # Таблица отслеживаемых пользователей
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tracked_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_user_id INTEGER,
            soundcloud_user_id INTEGER,
            soundcloud_username TEXT,
            track_last_check TEXT,
            like_last_check TEXT,
            UNIQUE(telegram_user_id, soundcloud_user_id)
        )
    ''')
    
    # Таблица отправленных треков
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sent_tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            track_id INTEGER,
            track_url TEXT,
            sent_to_user_id INTEGER,
            sent_date TEXT,
            UNIQUE(track_id, sent_to_user_id)
        )
    ''')
    
    # Таблица для статистики
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS bot_stats (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')
    
    conn.commit()
    conn.close()
    return db_path

class SoundCloudAPI:
    def __init__(self, client_id):
        self.client_id = client_id
        self.base_url = "https://api.soundcloud.com"
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        })
    
    def get_user_id(self, username):
        url = f"{self.base_url}/resolve"
        params = {
            'url': f"https://soundcloud.com/{username}",
            'client_id': self.client_id
        }
        try:
            response = self.session.get(url, params=params, timeout=10)
            if response.status_code == 200:
                data = response.json()
                return data.get('id')
            return None
        except Exception as e:
            logger.error(f"Error getting user ID: {e}")
            return None
    
    def get_user_tracks(self, user_id, limit=10):
        url = f"{self.base_url}/users/{user_id}/tracks"
        params = {
            'client_id': self.client_id,
            'limit': limit,
            'order': 'created_at'
        }
        try:
            response = self.session.get(url, params=params, timeout=10)
            if response.status_code == 200:
                return response.json()
            return []
        except Exception as e:
            logger.error(f"Error getting tracks: {e}")
            return []
    
    def get_user_likes(self, user_id, limit=10):
        url = f"{self.base_url}/users/{user_id}/likes"
        params = {
            'client_id': self.client_id,
            'limit': limit,
            'order': 'created_at'
        }
        try:
            response = self.session.get(url, params=params, timeout=10)
            if response.status_code == 200:
                return response.json()
            return []
        except Exception as e:
            logger.error(f"Error getting likes: {e}")
            return []

class MusicDownloader:
    def __init__(self):
        self.ydl = YoutubeDL(YDL_OPTIONS)
        # Создаем временную директорию для обложек
        os.makedirs('/tmp/covers', exist_ok=True)
    
    def download_track(self, track_url):
        try:
            # Скачивание аудио
            info = self.ydl.extract_info(track_url, download=True)
            
            track_info = {
                'title': info.get('title', 'Unknown'),
                'artist': info.get('artist', 'Unknown'),
                'duration': info.get('duration', 0),
                'uploader': info.get('uploader', 'Unknown'),
                'url': track_url,
                'thumbnail': info.get('thumbnail', '')
            }
            
            # Скачивание обложки
            cover_path = None
            if track_info['thumbnail']:
                cover_path = self.download_cover(track_info['thumbnail'], info.get('title', 'track'))
            
            audio_path = f"/tmp/{info.get('title', 'track')}.mp3"
            
            return {
                'audio_path': audio_path,
                'cover_path': cover_path,
                'info': track_info
            }
        except Exception as e:
            logger.error(f"Error downloading track: {e}")
            return None
    
    def download_cover(self, url, title):
        try:
            response = requests.get(url, timeout=10)
            if response.status_code == 200:
                cover_path = f"/tmp/covers/{title}_cover.jpg"
                img = Image.open(BytesIO(response.content))
                # Оптимизация размера для Telegram
                img.thumbnail((800, 800))
                img.save(cover_path, 'JPEG', quality=85, optimize=True)
                return cover_path
        except Exception as e:
            logger.error(f"Error downloading cover: {e}")
            return None

class SoundCloudBot:
    def __init__(self, token, soundcloud_client_id):
        self.token = token
        self.soundcloud = SoundCloudAPI(soundcloud_client_id)
        self.downloader = MusicDownloader()
        self.application = None
        self.db_path = init_db()
        self.start_time = datetime.now()
        
        # Создаем необходимые директории
        os.makedirs('/tmp', exist_ok=True)
        os.makedirs('/tmp/covers', exist_ok=True)
    
    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        welcome_text = """
🎵 *SoundCloud Tracker Bot*

Привет! Я помогу отслеживать новые треки и лайки пользователей SoundCloud!

*Основные команды:*
/track [username] - Начать отслеживать пользователя
/untrack [username] - Перестать отслеживать пользователя
/list - Показать отслеживаемых пользователей
/check - Проверить новые треки и лайки
/stats - Статистика бота
/help - Помощь
/clean - Очистить кэш

*Пример:* /track drake

🚀 *Бот работает на Railway 24/7!*
"""
        await update.message.reply_text(welcome_text, parse_mode=ParseMode.MARKDOWN)
    
    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        help_text = """
📖 *Полная помощь по использованию бота*

*Отслеживание пользователей:*
/track username - Начать отслеживать пользователя
/untrack username - Перестать отслеживать

*Управление:*
/list - Список отслеживаемых пользователей
/check - Ручная проверка обновлений
/stats - Статистика работы бота
/clean - Очистить временные файлы

*Как это работает:*
1. Бот проверяет новых треков каждые 5 минут
2. При обнаружении - скачивает MP3 и обложку
3. Отправляет вам в Telegram с ссылкой

*Особенности Railway:*
✅ Работает 24/7
✅ Автоматический перезапуск при ошибках
✅ Быстрое скачивание
✅ Оптимизированное хранение

*Ограничения:*
- Временное хранилище (очищается при перезапуске)
- Максимум 500MB временных файлов
"""
        await update.message.reply_text(help_text, parse_mode=ParseMode.MARKDOWN)
    
    async def stats(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Статистика бота"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        # Количество отслеживаемых пользователей
        cursor.execute('SELECT COUNT(DISTINCT soundcloud_user_id) FROM tracked_users WHERE telegram_user_id = ?', 
                      (update.effective_user.id,))
        tracked_count = cursor.fetchone()[0]
        
        # Количество отправленных треков
        cursor.execute('SELECT COUNT(*) FROM sent_tracks WHERE sent_to_user_id = ?', 
                      (update.effective_user.id,))
        sent_count = cursor.fetchone()[0]
        
        conn.close()
        
        # Время работы
        uptime = datetime.now() - self.start_time
        hours = uptime.seconds // 3600
        minutes = (uptime.seconds % 3600) // 60
        
        stats_text = f"""
📊 *Статистика бота*

👥 Отслеживаемых пользователей: {tracked_count}
🎵 Отправлено треков: {sent_count}
⏱ Время работы: {hours}ч {minutes}м
🔄 Интервал проверки: 5 минут
💾 Хранилище: Временное (/tmp)
🚀 Платформа: Railway

*Ограничения:*
- Данные очищаются при перезапуске
- Максимум 500MB временных файлов
        """
        await update.message.reply_text(stats_text, parse_mode=ParseMode.MARKDOWN)
    
    async def clean(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Очистка временных файлов"""
        try:
            # Очищаем папку с обложками
            if os.path.exists('/tmp/covers'):
                shutil.rmtree('/tmp/covers')
                os.makedirs('/tmp/covers', exist_ok=True)
            
            # Удаляем старые MP3 файлы
            for file in os.listdir('/tmp'):
                if file.endswith('.mp3'):
                    file_path = os.path.join('/tmp', file)
                    try:
                        os.remove(file_path)
                    except:
                        pass
            
            await update.message.reply_text("🧹 *Временные файлы очищены!*", parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            await update.message.reply_text(f"❌ Ошибка при очистке: {str(e)}")
    
    async def track_user(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await update.message.reply_text("❌ Укажите имя пользователя\nПример: /track drake")
            return
        
        username = context.args[0].strip().lower()
        
        # Валидация имени пользователя
        if not username or len(username) > 50:
            await update.message.reply_text("❌ Некорректное имя пользователя")
            return
        
        await update.message.reply_text(f"🔍 Ищу пользователя *{username}*...", parse_mode=ParseMode.MARKDOWN)
        
        user_id = self.soundcloud.get_user_id(username)
        
        if not user_id:
            await update.message.reply_text(f"❌ Пользователь '{username}' не найден на SoundCloud")
            return
        
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        try:
            # Проверяем, не отслеживается ли уже
            cursor.execute('''
                SELECT soundcloud_username FROM tracked_users 
                WHERE telegram_user_id = ? AND soundcloud_user_id = ?
            ''', (update.effective_user.id, user_id))
            
            if cursor.fetchone():
                await update.message.reply_text(f"⚠️ Пользователь *{username}* уже отслеживается", parse_mode=ParseMode.MARKDOWN)
                conn.close()
                return
            
            cursor.execute('''
                INSERT INTO tracked_users 
                (telegram_user_id, soundcloud_user_id, soundcloud_username, track_last_check, like_last_check)
                VALUES (?, ?, ?, ?, ?)
            ''', (update.effective_user.id, user_id, username, 
                  datetime.now().isoformat(), datetime.now().isoformat()))
            conn.commit()
            
            await update.message.reply_text(
                f"✅ *Начинаю отслеживать пользователя!*\n\n"
                f"👤 @{username}\n"
                f"🆔 ID: {user_id}\n"
                f"🔄 Проверка каждые 5 минут\n"
                f"📌 Для просмотра списка используйте /list",
                parse_mode=ParseMode.MARKDOWN
            )
            
            # Первоначальная проверка
            await self.check_user_tracks(update.effective_user.id, user_id, username, context)
            
        except Exception as e:
            await update.message.reply_text(f"❌ Ошибка: {str(e)}")
        finally:
            conn.close()
    
    async def untrack_user(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not context.args:
            await update.message.reply_text("❌ Укажите имя пользователя\nПример: /untrack drake")
            return
        
        username = context.args[0].strip().lower()
        
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute('''
            DELETE FROM tracked_users 
            WHERE telegram_user_id = ? AND soundcloud_username = ?
        ''', (update.effective_user.id, username))
        
        if cursor.rowcount > 0:
            await update.message.reply_text(f"✅ Перестал отслеживать *{username}*", parse_mode=ParseMode.MARKDOWN)
        else:
            await update.message.reply_text(f"❌ Пользователь *{username}* не отслеживается", parse_mode=ParseMode.MARKDOWN)
        
        conn.commit()
        conn.close()
    
    async def list_users(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT soundcloud_username, track_last_check, like_last_check 
            FROM tracked_users 
            WHERE telegram_user_id = ?
        ''', (update.effective_user.id,))
        
        users = cursor.fetchall()
        conn.close()
        
        if not users:
            await update.message.reply_text("📋 *Вы не отслеживаете ни одного пользователя*\n\nИспользуйте /track для добавления", parse_mode=ParseMode.MARKDOWN)
            return
        
        text = "📋 *Отслеживаемые пользователи:*\n\n"
        for i, (username, track_check, like_check) in enumerate(users, 1):
            track_time = track_check[:16] if track_check else "Никогда"
            like_time = like_check[:16] if like_check else "Никогда"
            text += f"{i}. *@{username}*\n"
            text += f"   🎵 Треки: {track_time}\n"
            text += f"   ❤️ Лайки: {like_time}\n\n"
        
        await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)
    
    async def check_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text("🔄 *Проверяю обновления...*", parse_mode=ParseMode.MARKDOWN)
        
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT soundcloud_user_id, soundcloud_username 
            FROM tracked_users 
            WHERE telegram_user_id = ?
        ''', (update.effective_user.id,))
        
        users = cursor.fetchall()
        conn.close()
        
        if not users:
            await update.message.reply_text("❌ У вас нет отслеживаемых пользователей")
            return
        
        found_new = 0
        for user_id, username in users:
            new_tracks = await self.check_user_tracks(update.effective_user.id, user_id, username, context)
            if new_tracks:
                found_new += 1
        
        if found_new == 0:
            await update.message.reply_text("📭 *Новых треков или лайков не найдено*", parse_mode=ParseMode.MARKDOWN)
        else:
            await update.message.reply_text(f"✅ *Найдены новые треки у {found_new} пользователей!*", parse_mode=ParseMode.MARKDOWN)
    
    async def check_user_tracks(self, telegram_user_id, soundcloud_user_id, username, context):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT track_last_check, like_last_check 
            FROM tracked_users 
            WHERE telegram_user_id = ? AND soundcloud_user_id = ?
        ''', (telegram_user_id, soundcloud_user_id))
        
        result = cursor.fetchone()
        if not result:
            return False
        
        new_tracks_found = False
        
        try:
            # Получаем новые треки
            tracks = self.soundcloud.get_user_tracks(soundcloud_user_id, limit=5)
            
            for track in tracks:
                track_id = track.get('id')
                if not track_id:
                    continue
                
                cursor.execute('''
                    SELECT id FROM sent_tracks 
                    WHERE track_id = ? AND sent_to_user_id = ?
                ''', (track_id, telegram_user_id))
                
                if not cursor.fetchone():
                    await self.send_track_to_user(telegram_user_id, track, username, context)
                    
                    cursor.execute('''
                        INSERT INTO sent_tracks (track_id, track_url, sent_to_user_id, sent_date)
                        VALUES (?, ?, ?, ?)
                    ''', (track_id, track.get('permalink_url'), 
                          telegram_user_id, datetime.now().isoformat()))
                    new_tracks_found = True
            
            # Получаем новые лайки
            likes = self.soundcloud.get_user_likes(soundcloud_user_id, limit=5)
            
            for like in likes:
                track = like.get('track', {})
                if not track:
                    continue
                    
                track_id = track.get('id')
                if not track_id:
                    continue
                
                cursor.execute('''
                    SELECT id FROM sent_tracks 
                    WHERE track_id = ? AND sent_to_user_id = ?
                ''', (track_id, telegram_user_id))
                
                if not cursor.fetchone():
                    await self.send_track_to_user(telegram_user_id, track, username, context, is_like=True)
                    
                    cursor.execute('''
                        INSERT INTO sent_tracks (track_id, track_url, sent_to_user_id, sent_date)
                        VALUES (?, ?, ?, ?)
                    ''', (track_id, track.get('permalink_url'), 
                          telegram_user_id, datetime.now().isoformat()))
                    new_tracks_found = True
            
            # Обновляем время проверки
            cursor.execute('''
                UPDATE tracked_users 
                SET track_last_check = ?, like_last_check = ?
                WHERE telegram_user_id = ? AND soundcloud_user_id = ?
            ''', (datetime.now().isoformat(), datetime.now().isoformat(), 
                  telegram_user_id, soundcloud_user_id))
            
            conn.commit()
            
        except Exception as e:
            logger.error(f"Error checking tracks for {username}: {e}")
        finally:
            conn.close()
        
        return new_tracks_found
    
    async def send_track_to_user(self, user_id, track, username, context, is_like=False):
        try:
            track_url = track.get('permalink_url')
            title = track.get('title', 'Unknown Title')
            artist = track.get('user', {}).get('username', 'Unknown Artist')
            
            if not track_url:
                return
            
            # Скачиваем трек
            download_result = self.downloader.download_track(track_url)
            
            if not download_result:
                # Если скачивание не удалось, отправляем ссылку
                message = f"🎵 *Новый {'лайк' if is_like else 'трек'} от {username}!*\n\n"
                message += f"🎵 {title}\n"
                message += f"👤 {artist}\n"
                message += f"🔗 {track_url}"
                
                await context.bot.send_message(
                    chat_id=user_id,
                    text=message,
                    parse_mode=ParseMode.MARKDOWN
                )
                return
            
            # Отправляем обложку, если есть
            if download_result.get('cover_path') and os.path.exists(download_result['cover_path']):
                with open(download_result['cover_path'], 'rb') as photo:
                    await context.bot.send_photo(
                        chat_id=user_id,
                        photo=photo,
                        caption=f"🎵 *Новый {'лайк' if is_like else 'трек'} от {username}!*\n\n"
                               f"🎵 {title}\n"
                               f"👤 {artist}",
                        parse_mode=ParseMode.MARKDOWN
                    )
            
            # Отправляем аудио
            if download_result.get('audio_path') and os.path.exists(download_result['audio_path']):
                with open(download_result['audio_path'], 'rb') as audio:
                    await context.bot.send_audio(
                        chat_id=user_id,
                        audio=audio,
                        title=title,
                        performer=artist,
                        duration=track.get('duration', 0) // 1000,
                        caption=f"🔗 {track_url}",
                        parse_mode=ParseMode.MARKDOWN
                    )
            
            # Очищаем временные файлы
            try:
                if download_result.get('audio_path') and os.path.exists(download_result['audio_path']):
                    os.remove(download_result['audio_path'])
                if download_result.get('cover_path') and os.path.exists(download_result['cover_path']):
                    os.remove(download_result['cover_path'])
            except:
                pass
                
        except Exception as e:
            logger.error(f"Error sending track: {e}")
            # Отправляем ссылку как запасной вариант
            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text=f"🎵 *Новый {'лайк' if is_like else 'трек'} от {username}!*\n\n"
                         f"🎵 {title}\n"
                         f"👤 {artist}\n"
                         f"🔗 {track_url}",
                    parse_mode=ParseMode.MARKDOWN
                )
            except:
                pass
    
    async def scheduled_check(self, context: ContextTypes.DEFAULT_TYPE):
        """Периодическая проверка всех пользователей"""
        logger.info("🔄 Running scheduled check...")
        
        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            
            cursor.execute('SELECT DISTINCT telegram_user_id FROM tracked_users')
            users = cursor.fetchall()
            conn.close()
            
            for (user_id,) in users:
                await self.check_all_users(user_id, context)
                
            logger.info(f"✅ Scheduled check completed for {len(users)} users")
            
        except Exception as e:
            logger.error(f"Error in scheduled check: {e}")
    
    async def check_all_users(self, telegram_user_id, context):
        """Проверить всех пользователей для данного Telegram пользователя"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT soundcloud_user_id, soundcloud_username 
            FROM tracked_users 
            WHERE telegram_user_id = ?
        ''', (telegram_user_id,))
        
        users = cursor.fetchall()
        conn.close()
        
        for user_id, username in users:
            try:
                await self.check_user_tracks(telegram_user_id, user_id, username, context)
            except Exception as e:
                logger.error(f"Error checking user {username}: {e}")
    
    async def error_handler(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        logger.error(f"Update {update} caused error {context.error}")
        
        # Отправляем сообщение об ошибке пользователю
        if update and update.effective_user:
            try:
                await context.bot.send_message(
                    chat_id=update.effective_user.id,
                    text="❌ Произошла ошибка. Бот продолжает работать, но попробуйте позже."
                )
            except:
                pass
    
    def run(self):
        """Запуск бота"""
        logger.info("🚀 Starting SoundCloud Bot on Railway...")
        
        # Инициализация базы данных
        init_db()
        
        # Создание приложения
        self.application = Application.builder().token(self.token).build()
        
        # Регистрация команд
        self.application.add_handler(CommandHandler("start", self.start))
        self.application.add_handler(CommandHandler("help", self.help_command))
        self.application.add_handler(CommandHandler("track", self.track_user))
        self.application.add_handler(CommandHandler("untrack", self.untrack_user))
        self.application.add_handler(CommandHandler("list", self.list_users))
        self.application.add_handler(CommandHandler("check", self.check_command))
        self.application.add_handler(CommandHandler("stats", self.stats))
        self.application.add_handler(CommandHandler("clean", self.clean))
        
        # Обработчик ошибок
        self.application.add_error_handler(self.error_handler)
        
        # Настройка периодической проверки
        job_queue = self.application.job_queue
        if job_queue:
            job_queue.run_repeating(self.scheduled_check, interval=300, first=60)
            logger.info("⏰ Scheduled checks set to every 5 minutes")
        
        # Запуск с webhook для Railway
        if RAILWAY_ENVIRONMENT:
            logger.info(f"🔄 Starting with webhook on port {PORT}...")
            app_name = os.environ.get('RAILWAY_SERVICE_NAME', 'soundcloud-bot')
            webhook_url = f"https://{app_name}.up.railway.app/webhook/{self.token}"
            
            logger.info(f"🔗 Webhook URL: {webhook_url}")
            
            self.application.run_webhook(
                listen="0.0.0.0",
                port=PORT,
                url_path=f"/webhook/{self.token}",
                webhook_url=webhook_url
            )
        else:
            logger.info("🔄 Starting with polling (local development)...")
            self.application.run_polling()

def main():
    """Главная функция"""
    if not TOKEN or not SOUNDCLOUD_CLIENT_ID:
        logger.error("❌ Please set TELEGRAM_TOKEN and SOUNDCLOUD_CLIENT_ID environment variables")
        return
    
    bot = SoundCloudBot(TOKEN, SOUNDCLOUD_CLIENT_ID)
    bot.run()

if __name__ == "__main__":
    main()