"""Obtain the owner's numeric Telegram ID for a NEW, stopped bot only.
Run: python scripts/owner_id.py --bootstrap-new-bot
Reads BOT_TOKEN from environment/.env. Prints only a numeric owner candidate.
Never auto-writes OWNER_TELEGRAM_ID or grants permissions.
"""
import argparse
import asyncio
import logging
import os
import secrets
import sys
import time
from dotenv import load_dotenv
import httpx


async def main():
    load_dotenv()
    token=os.getenv('BOT_TOKEN','')
    if not token or token.startswith('REPLACE'):
        print('ضعي التوكن الجديد في .env أولاً.')
        return 1
    logging.disable(logging.CRITICAL)
    base='https://api.telegram.org/bot'+token
    async with httpx.AsyncClient(timeout=30) as c:
        async def api(method,**data):
            r=await c.post(base+'/'+method,json=data)
            body=r.json()
            if r.status_code!=200 or not body.get('ok'):
                raise RuntimeError('Telegram request failed')
            return body['result']
        info=await api('getWebhookInfo')
        if info.get('url'):
            print('يوجد Webhook نشط. لن تغيّره هذه الأداة. استخدمي /id في البوت المشغّل بدلاً منها.')
            return 1
        me=await api('getMe')
        challenge='owner_'+secrets.token_hex(8)
        print('تهيئة بوت جديد فقط: لا تشغلي نسخة polling أخرى بالتزامن.')
        print('افتحي https://t.me/'+me['username'])
        print('من حساب البتول نفسه أرسلي خلال دقيقتين النص التالي حرفياً:')
        print('/start '+challenge)
        deadline=time.monotonic()+120
        offset=None
        while time.monotonic()<deadline:
            data={'timeout':20,'allowed_updates':['message']}
            if offset is not None:
                data['offset']=offset
            updates=await api('getUpdates',**data)
            for update in updates:
                offset=update['update_id']+1
                m=update.get('message',{})
                if m.get('chat',{}).get('type')=='private' and m.get('text')=='/start '+challenge:
                    uid=m.get('from',{}).get('id')
                    if type(uid) is int and uid>0:
                        print('OWNER_TELEGRAM_ID='+str(uid))
                        print('انسخي هذا المعرف يدوياً إلى Render. تحققي أن المرسل هو حسابك.')
                        print('لم تُمنح صلاحيات تلقائياً، ولم يتم تغيير Webhook.')
                        return 0
        print('انتهت مهلة التحقق دون رسالة مطابقة.')
        return 1


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='Bootstrap numeric owner ID for a stopped NEW bot only')
    parser.add_argument('--bootstrap-new-bot',action='store_true',required=True,
                        help='Acknowledge that getUpdates can consume pending messages on a new bot')
    parser.parse_args()
    try:
        sys.exit(asyncio.run(main()))
    except Exception as exc:
        print('تعذّر التحقق. نوع الخطأ فقط: '+type(exc).__name__+'. افحصي اتصالك وصلاحية التوكن دون نشره.')
        sys.exit(1)
