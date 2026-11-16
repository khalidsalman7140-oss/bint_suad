"""Telegram handlers. No model output is trusted for administrator authorization."""
import html
import logging
import re
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import Forbidden, BadRequest, NetworkError, RetryAfter
from telegram.ext import (Application, ChatMemberHandler, CommandHandler,
                          MessageHandler, filters)
from .ai import NAME, AIUnavailable, scrub

log = logging.getLogger('bint_suad')
COMMANDS = [
 ('start','بدء البوت ورابط الإضافة'),('help','المساعدة والأوامر'),('about','معلومات البوت'),
 ('welcome_on','تفعيل الترحيب'),('welcome_off','إيقاف الترحيب'),
 ('ai_on','تفعيل الرد الذكي'),('ai_off','إيقاف الرد الذكي'),
 ('settings','إعدادات المحادثة'),('status','حالة البوت'),('clear','مسح سياقك؛ clear all للمشرف'),
 ('interaction','quiet أو balanced أو active للمشرف'),
 ('privacy','سياسة الخصوصية'),('forgetme','حذف سياقك وإحصاءاتك من هذه المحادثة'),
 ('id','معرّف حسابك الرقمي'),('ai_test','اختبار اتصال الذكاء الاصطناعي للمالكة'),
]
WELCOME = '''👽 يا هلا والله بـ {mention} 💗

نورت المكان بوجودك، وأهلاً وسهلاً بك بيننا.

نتمنى لك أجمل الأوقات معنا 🦋✨

𓆩 𝑩𝒊𝒏𝒕_𝑺𝒖𝒂𝒅 𓆪'''
PRIVACY = '''الخصوصية: الردود الذكية ترسل نص الرسالة وسياقك المحدود إلى OpenRouter ومزوّد النموذج.
في quiet نعالج الرسائل الخاصة والمنشن والرد المباشر واسم البوت فقط. balanced وactive يرسلان أيضاً رسائل مرشحة من المجموعة لتحليل ضرورة الرد؛ تفعيلهما يتطلب إبلاغ الأعضاء.
السياق منفصل حسب المجموعة والموضوع والمستخدم ويُحذف آلياً حسب المدة المضبوطة؛ /clear لمسح سياقك و/forgetme لحذف إحصاءاتك أيضاً من هذه المحادثة.
نحجب أنماطاً شائعة للمفاتيح والبريد والأرقام، لكن الحجب ليس ضماناً لاكتشاف كل معلومة حساسة. لا ترسل أسراراً أو بيانات خاصة.
تُخزن التحديثات مؤقتاً لضمان التسليم ثم يُمحى محتواها بعد المعالجة، أو خلال دورة التنظيف بعد 24 ساعة عند تعثرها. لا نسجل نص المحادثات في سجل الأخطاء.
إحصاءات المعرّفات لمدة 30 يوماً، وسجلات الأخطاء غير النصية 7 أيام. /ai_off يوقف المعالجة الذكية لهذه المحادثة؛ لا يوقف استقبال تيليجرام للتحديثات.'''


def addressed(message, username, bot_id):
    if message.chat.type == ChatType.PRIVATE:
        return True
    if message.reply_to_message and message.reply_to_message.from_user:
        if message.reply_to_message.from_user.id == bot_id:
            return True
    text = message.text or ''
    if username and re.search(r'@'+re.escape(username)+r'\b',text,re.I):
        return True
    # These are invocation names only. Understanding of arbitrary messages is done by the model.
    return bool(re.search(r'(?<!\w)(?:بنت[ _]?سعاد|bint[ _]?suad)(?!\w)',text,re.I)
                or '𝑩𝒊𝒏𝒕_𝑺𝒖𝒂𝒅' in text)


def member_present(member):
    return member.status in (ChatMemberStatus.MEMBER,ChatMemberStatus.ADMINISTRATOR,
                             ChatMemberStatus.OWNER) or (
        member.status == ChatMemberStatus.RESTRICTED and bool(getattr(member,'is_member',False)))


class Handlers:
    def __init__(self, cfg, store, agent):
        self.cfg, self.store, self.agent = cfg,store,agent
        self.application = None
        self.retry_updates = set()
        self.processing_attempt = 1
        self.username = ''
        self.bot_id = 0

    def build(self, bot=None):
        builder = Application.builder().updater(None).concurrent_updates(False)
        if bot is not None:
            builder = builder.bot(bot)
        else:
            builder = builder.token(self.cfg.bot_token.get_secret_value()).connect_timeout(10).read_timeout(20)
        app = builder.build()
        app.add_handler(ChatMemberHandler(self.my_membership,ChatMemberHandler.MY_CHAT_MEMBER))
        app.add_handler(ChatMemberHandler(self.membership,ChatMemberHandler.CHAT_MEMBER))
        app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS,self.new_members))
        app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE,self.migrated))
        app.add_handler(CommandHandler([x[0] for x in COMMANDS],self.command))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,self.message))
        app.add_error_handler(self.error)
        self.application = app
        return app

    async def initialize_identity(self):
        me = self.application.bot.bot
        self.username, self.bot_id = me.username or '',me.id
        await self.application.bot.set_my_commands([BotCommand(*x) for x in COMMANDS])

    async def admin(self, update):
        user,chat = update.effective_user,update.effective_chat
        if not user:
            return False
        if user.id == self.cfg.owner_telegram_id:
            return True
        if chat.type == ChatType.PRIVATE:
            return False
        member = await self.application.bot.get_chat_member(chat.id,user.id)
        return member.status in (ChatMemberStatus.OWNER,ChatMemberStatus.ADMINISTRATOR)

    async def say(self, message, text, **kwargs):
        # Plain text by default: model cannot inject HTML links/mentions through parse_mode.
        if 'reply_parameters' not in kwargs:
            from telegram import ReplyParameters
            kwargs['reply_parameters'] = ReplyParameters(message.message_id,allow_sending_without_reply=True)
        sent = await message.reply_text(text[:3900],**kwargs)
        if message.chat.type == ChatType.CHANNEL:
            await self.store.pool.execute('''INSERT INTO outgoing(chat_id,message_id)
            VALUES($1,$2) ON CONFLICT DO NOTHING''',sent.chat_id,sent.message_id)

    async def settings_text(self, chat_id):
        r = await self.store.pool.fetchrow('SELECT * FROM chats WHERE id=$1',chat_id)
        return (f'الترحيب: {"مفعل" if r["welcome"] else "متوقف"}\n'
                f'الذكاء الاصطناعي: {"مفعل" if r["ai"] else "متوقف"}\n'
                f'التفاعل: {r["interaction"]}\n'
                f'نشر ردود القناة: {"مفعل" if r["channel_ai"] else "متوقف"}\n'
                f'السياق: {self.cfg.memory_messages} رسالة، {self.cfg.memory_ttl_hours} ساعة\n'
                'الأوامر: /welcome_on /welcome_off /ai_on /ai_off\n'
                '/interaction quiet|balanced|active\n'
                'الصلاحيات تتحدد بمعرّف الحساب الرقمي وليس بالاسم.')

    async def status_text(self):
        return (f'{NAME}\nالخدمة تستقبل الأوامر ✅\n'
                f'آخر حالة لطلب الذكاء الاصطناعي: {self.agent.last["state"]}\n'
                'not_checked لا تعني اتصالاً ناجحاً. التحقق الحي عبر /ai_test للمالكة.\n'
                'لا يوجد تصفح إنترنت؛ قد يخطئ النموذج.')

    async def command(self, update, context):
        m,chat,user = update.effective_message,update.effective_chat,update.effective_user
        if not m or not chat or chat.type == ChatType.CHANNEL or not user or user.is_bot:
            return
        await self.store.chat(chat)
        await self.store.touch_user(chat.id,user.id)
        await self.store.increment('commands_received')
        if self.processing_attempt == 1 and not await self.store.permit(f'command:{chat.id}:{user.id}',5,3):
            return
        command = (m.text or '').split()[0].split('@')[0].lower()[1:]
        if command == 'start':
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton('إضافة إلى مجموعة',url=f'https://t.me/{self.username}?startgroup=true')],
                [InlineKeyboardButton('إضافة مشرفاً لقناة',url=f'https://t.me/{self.username}?startchannel&admin=post_messages')]])
            await self.say(m,f'أهلاً بك في {NAME} 💗\nالمالكة المسجلة: {self.cfg.owner_name}.\n'
                'أضفيني إلى مجموعتك، ثم أرسلي منشن أو رداً على رسائلي.\n'
                'الترحيب مفعل، والتفاعل الهادئ افتراضياً. /help و/privacy',reply_markup=keyboard)
        elif command == 'help':
            await self.say(m,'\n'.join('/'+a+' — '+b for a,b in COMMANDS)+
                '\nالأوامر الإدارية لمشرفي المجموعة أو المالكة المسجلة فقط.\n'
                'المحادثات الصوتية والصور والبحث الحي ليست مدعومة في هذا الإصدار.')
        elif command == 'about':
            await self.say(m,f'{NAME}\nمساعدة ترحيب ومحادثة مرتبطة بـ OpenRouter.\n'
                f'المالكة المسجلة: {self.cfg.owner_name}. الاسم ليس إثبات صلاحية.\n'
                'يمكنها عرض الحالة والإعدادات والمساعدة ومسح سياقك بطلب طبيعي، ولا تنفذ إدارة أعضاء آلياً.')
        elif command == 'privacy':
            await self.say(m,PRIVACY)
        elif command == 'id':
            await self.say(m,f'معرّف حسابك: {user.id}\nمعرّف المحادثة: {chat.id}')
        elif command == 'status':
            await self.say(m,await self.status_text())
        elif command == 'settings':
            if not await self.admin(update):
                return await self.say(m,'عرض الإعدادات متاح للمشرفين والمالكة فقط.')
            await self.say(m,await self.settings_text(chat.id))
        elif command in ('welcome_on','welcome_off','ai_on','ai_off','interaction'):
            if not await self.admin(update):
                return await self.say(m,'هذا الأمر للمشرفين أو المالكة المسجلة فقط.')
            if command == 'interaction':
                level = context.args[0].lower() if context.args else ''
                if level not in ('quiet','balanced','active'):
                    return await self.say(m,'استخدمي /interaction quiet أو balanced أو active')
                await self.store.set_chat(chat.id,interaction=level)
                await self.say(m,'تم ضبط التفاعل على '+level+
                    ('\nتنبيه خصوصية للأعضاء: الرسائل المرشحة هنا ستُرسل لخدمة الذكاء الاصطناعي لتحليل ضرورة المشاركة. /privacy'
                    if level != 'quiet' else ''))
            else:
                key = 'welcome' if command.startswith('welcome') else 'ai'
                await self.store.set_chat(chat.id,**{key:command.endswith('_on')})
                await self.say(m,'تم حفظ الإعداد ✅')
        elif command == 'clear':
            if context.args and context.args[0].lower() == 'all':
                if not await self.admin(update):
                    return await self.say(m,'مسح سياق الجميع يتطلب صلاحية مشرف.')
                await self.store.clear(chat.id)
                await self.say(m,'تم مسح سياق جميع المستخدمين في هذه المحادثة.')
            else:
                await self.store.clear(chat.id,user.id)
                await self.say(m,'تم مسح سياقك في هذه المحادثة وجميع مواضيعها.')
        elif command == 'forgetme':
            await self.store.clear(chat.id,user.id)
            await self.store.pool.execute('DELETE FROM participants WHERE chat_id=$1 AND user_id=$2',chat.id,user.id)
            await self.say(m,'تم حذف سياقك وإحصاء مشاركتك من هذه المحادثة. أي تفاعل جديد ينشئ سجلاً جديداً.')
        elif command == 'ai_test':
            if user.id != self.cfg.owner_telegram_id:
                return await self.say(m,'فحص الاتصال الحي للمالكة المسجلة فقط.')
            if not await self.store.permit('ai_test',60):
                return await self.say(m,'انتظري دقيقة بين اختبارات الاتصال.')
            try:
                result = await self.agent.decide('أجب باختصار: هل تستقبل هذه الرسالة؟',[],owner=True)
                await self.say(m,'نجح طلب حقيقي إلى النموذج ✅\n'+result['answer'])
                await self.store.increment('ai_requests_ok')
            except AIUnavailable:
                await self.say(m,'فشل فحص الاتصال: '+str(self.agent.last.get('code')))

    async def welcome(self, chat, user, message=None):
        if user.is_bot:
            return
        conf = await self.store.chat(chat)
        if not conf['welcome'] or not conf['active']:
            return
        if not await self.store.welcome_claim(chat.id,user.id):
            return
        mention = f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'
        try:
            await self.application.bot.send_message(chat_id=chat.id,
                text=WELCOME.format(mention=mention),parse_mode=ParseMode.HTML,
                message_thread_id=getattr(message,'message_thread_id',None))
        except Exception:
            # A failed send must not permanently consume the join deduplication claim.
            await self.store.pool.execute('DELETE FROM welcome_events WHERE chat_id=$1 AND user_id=$2',chat.id,user.id)
            raise
        await self.store.increment('welcomes_sent')

    async def new_members(self, update, context):
        for user in update.effective_message.new_chat_members:
            await self.welcome(update.effective_chat,user,update.effective_message)

    async def membership(self, update, context):
        event = update.chat_member
        if not member_present(event.old_chat_member) and member_present(event.new_chat_member):
            await self.welcome(event.chat,event.new_chat_member.user)

    async def my_membership(self, update, context):
        event = update.my_chat_member
        await self.store.chat(event.chat)
        now = member_present(event.new_chat_member)
        was = member_present(event.old_chat_member)
        await self.store.set_chat(event.chat.id,active=now)
        if now and not was and event.chat.type in (ChatType.GROUP,ChatType.SUPERGROUP):
            await self.application.bot.send_message(event.chat.id,
                f'تم تفعيل {NAME} 💗\nالترحيب يعمل تلقائياً. التفاعل الهادئ بالمنشن أو الرد المباشر.\n'
                'الرسائل المختارة للرد ستُرسل إلى OpenRouter؛ اطلعي على /privacy.\n'
                'لفهم كامل المجموعة يجب ضبط وضع الخصوصية والصلاحيات وفق دليل التشغيل. /settings')

    async def migrated(self, update, context):
        m = update.effective_message
        old_id = m.migrate_from_chat_id or m.chat_id
        new_id = m.migrate_to_chat_id or m.chat_id
        # Preserve preferences, purge old context instead of mixing identities.
        old = await self.store.pool.fetchrow('SELECT * FROM chats WHERE id=$1',old_id)
        new_chat = await self.application.bot.get_chat(new_id)
        await self.store.chat(new_chat)
        if old:
            await self.store.set_chat(new_id,**{k:old[k] for k in ('welcome','ai','interaction','channel_ai')})
            await self.store.set_chat(old_id,active=False)
            await self.store.clear(old_id)

    async def message(self, update, context):
        m,chat,user = update.effective_message,update.effective_chat,update.effective_user
        if not m or not chat:
            return
        conf = await self.store.chat(chat)
        await self.store.increment('text_messages_received')
        is_channel = chat.type == ChatType.CHANNEL
        if not conf['active'] or not conf['ai']:
            return
        if is_channel:
            if user and user.is_bot:
                return
            if await self.store.pool.fetchval('SELECT EXISTS(SELECT 1 FROM outgoing WHERE chat_id=$1 AND message_id=$2)',chat.id,m.message_id):
                return
            # Explicit owner opt-in from dashboard; posts a NEW channel message, not a comment.
            if not conf['channel_ai']:
                return
            uid = 0  # Channel-wide stream, no member identity available.
        else:
            # Anonymous administrators and sender_chat identities cannot be authorized as owners.
            if not user or user.is_bot or m.sender_chat:
                return
            uid = user.id
        direct = is_channel or addressed(m,self.username,self.bot_id)
        if conf['interaction']=='quiet' and not direct:
            return
        if len(m.text or '') > self.cfg.max_input_chars:
            if direct:
                await self.say(m,f'الرسالة طويلة؛ اختصريها إلى {self.cfg.max_input_chars} حرفاً أو أقل.')
            return
        # Every candidate call counts against the budget, even if the agent elects silence.
        if self.processing_attempt == 1 and not await self.store.permit(f'user:{chat.id}:{uid}',self.cfg.user_cooldown_seconds):
            return
        if self.processing_attempt == 1 and chat.type != ChatType.PRIVATE and not await self.store.permit(f'group:{chat.id}',self.cfg.group_cooldown_seconds):
            return
        if not await self.store.permit(f'hour:chat:{chat.id}',3600,self.cfg.max_ai_per_hour):
            if direct:
                await self.say(m,'بلغت هذه المحادثة حد طلبات الذكاء الاصطناعي لهذه الساعة.')
            return
        # Global cap prevents many groups from multiplying spend without limit.
        if not await self.store.permit('hour:global',3600,self.cfg.max_ai_per_hour*5):
            return
        if not is_channel:
            await self.store.touch_user(chat.id,uid)
        thread = m.message_thread_id or 0
        history = await self.store.history(chat.id,thread,uid,self.cfg.memory_messages,
                                          self.cfg.memory_ttl_hours)
        try:
            result = await self.agent.decide(m.text,history,mode=conf['interaction'],direct=direct,
                                             owner=uid==self.cfg.owner_telegram_id)
        except AIUnavailable:
            await self.store.increment('ai_requests_failed')
            await self.store.error('AI_'+str(self.agent.last.get('code','unavailable')))
            if direct:
                await self.say(m,'تعذّر الاتصال بالمساعدة الذكية الآن. حاولي بعد قليل؛ لم يتم توليد إجابة.')
            return
        await self.store.increment('ai_requests_ok')
        if not direct and not result['respond']:
            return
        action = result['action']
        if action=='settings':
            answer = await self.settings_text(chat.id) if (not is_channel and await self.admin(update)) else 'عرض الإعدادات يتطلب مشرفاً أو المالكة.'
        elif action=='status':
            answer = await self.status_text()
        elif action=='help':
            answer = 'للمساعدة /help، للإعدادات /settings، لمسح سياقك /clear. لا يمكنني إدارة الأعضاء أو تصفح الإنترنت.'
        elif action=='clear_self':
            if is_channel:
                return  # No attributable user to authorize a conversational action in channels.
            await self.store.clear(chat.id,uid)
            return await self.say(m,'تم مسح سياقك في هذه المحادثة.')
        else:
            answer = result['answer']
        if not answer:
            if direct:
                await self.say(m,'لم يصلني جواب صالح من النموذج؛ أعيدي صياغة طلبك أو حاولي لاحقاً.')
            return
        await self.say(m,answer)
        await self.store.increment('ai_replies_sent')
        if not is_channel:
            await self.store.remember(chat.id,thread,uid,scrub(m.text),scrub(answer),self.cfg.memory_messages)

    async def error(self, update, context):
        exc = context.error
        code = type(exc).__name__
        log.error('telegram_handler_error code=%s',code)  # Do not log exception strings/tracebacks.
        await self.store.error(code)
        if isinstance(exc,(Forbidden,BadRequest)):
            await self.store.increment('telegram_send_rejected')
        elif isinstance(update,Update):
            # Network/DB/unexpected failures use the bounded durable retry queue.
            # Permanent BadRequest must be checked first: it subclasses NetworkError.
            self.retry_updates.add(update.update_id)
            if not isinstance(exc,(NetworkError,RetryAfter)):
                await self.store.increment('handler_errors')
