"""No live credentials: Telegram/OpenRouter are simulated; PostgreSQL is real."""
import json
import os
from urllib.parse import parse_qs
import httpx
import pytest
import pytest_asyncio
from telegram import Update
from telegram.ext import ExtBot
from telegram.request import HTTPXRequest
from app.ai import Agent
from app.bot import Handlers
from app.config import Settings
from app.storage import Store


@pytest.fixture
def cfg():
    return Settings(_env_file=None,
        bot_token='123456789:TEST_ONLY_NOT_A_REAL_TELEGRAM_TOKEN',
        openrouter_api_key='test-only-openrouter-not-real',
        openrouter_model='test/model',
        database_url=os.getenv('TEST_DATABASE_URL','postgresql://invalid/invalid'),
        webhook_url='https://example.test',webhook_secret='test_webhook_'+'x'*40,
        admin_password='test_admin_password_'+'x'*32,owner_telegram_id=1001,
        user_cooldown_seconds=1,group_cooldown_seconds=1)


@pytest_asyncio.fixture
async def store(cfg):
    dsn=os.getenv('TEST_DATABASE_URL')
    if not dsn:
        pytest.skip('TEST_DATABASE_URL is required for real PostgreSQL integration tests')
    if 'test' not in dsn.rsplit('/',1)[-1]:
        pytest.fail('Use a disposable database whose name contains test; tests truncate it')
    s=Store(dsn)
    await s.open()
    await s.pool.execute('TRUNCATE chats,participants,context_messages,inbox,metrics,error_events,welcome_events,rate_limits,outgoing RESTART IDENTITY CASCADE')
    yield s
    await s.close()


class FakeTelegram:
    def __init__(self):
        self.calls=[]
        self.sent=[]
        self.next_message=500
        self.fail_send=None
        self.bot_user={'id':777,'is_bot':True,'first_name':'Bint Suad','username':'BintSuadTestBot'}

    def transport(self,req):
        method=req.url.path.rsplit('/',1)[-1].lower()
        params={k:v[-1] for k,v in parse_qs(req.content.decode()).items()}
        self.calls.append((method,params))
        if method=='getme':
            result=self.bot_user
        elif method=='sendmessage':
            if self.fail_send:
                fail=self.fail_send
                self.fail_send=None
                return httpx.Response(fail,json={'ok':False,'error_code':fail,'description':'test simulated failure'})
            self.next_message+=1
            chat_id=int(params['chat_id'])
            result={'message_id':self.next_message,'date':1700000000,
                'chat':{'id':chat_id,'type':'private' if chat_id>0 else 'supergroup'},
                'from':self.bot_user,'text':params['text']}
            self.sent.append(params)
        elif method=='getchatmember':
            uid=int(params['user_id'])
            result={'status':'administrator' if uid==2002 else 'member',
                    'user':{'id':uid,'is_bot':False,'first_name':'test'}}
            if uid==2002:
                result.update(can_be_edited=False,is_anonymous=False,can_manage_chat=True,
                              can_delete_messages=True,can_manage_video_chats=False,
                              can_restrict_members=False,can_promote_members=False,
                              can_change_info=False,can_invite_users=False,
                              can_post_stories=False,can_edit_stories=False,can_delete_stories=False)
        elif method=='getchat':
            result={'id':int(params['chat_id']),'type':'supergroup','title':'new group','accent_color_id':1,'max_reaction_count':1}
        else:
            result=True
        return httpx.Response(200,json={'ok':True,'result':result})

    def bot(self,cfg):
        req=HTTPXRequest(httpx_kwargs={'transport':httpx.MockTransport(self.transport)})
        return ExtBot(token=cfg.bot_token.get_secret_value(),request=req)


class FakeProvider:
    def __init__(self):
        self.calls=[]
        self.response={'respond':True,'answer':'أهلاً! كيف أساعدك؟','action':'none'}
        self.status=200
        self.statuses=[]

    def transport(self,req):
        self.calls.append(json.loads(req.content))
        status=self.statuses.pop(0) if self.statuses else self.status
        if status!=200:
            return httpx.Response(status,json={'error':{'message':'simulated'}})
        content=self.response if isinstance(self.response,str) else json.dumps(self.response,ensure_ascii=False)
        return httpx.Response(200,json={'choices':[{'message':{'content':content}}]})

    def agent(self,cfg):
        return Agent(cfg,client=httpx.AsyncClient(transport=httpx.MockTransport(self.transport)))


@pytest.fixture
def fake_tg():
    return FakeTelegram()


@pytest.fixture
def provider():
    return FakeProvider()


@pytest_asyncio.fixture
async def harness(cfg,store,fake_tg,provider):
    agent=provider.agent(cfg)
    h=Handlers(cfg,store,agent)
    app=h.build(fake_tg.bot(cfg))
    await app.initialize()
    await h.initialize_identity()
    yield h,app,agent
    await app.shutdown()
    await agent.close()


def make_update(text='مرحبا',chat=-10010,user=3003,update_id=1,thread=None,**extra):
    message={'message_id':update_id,'date':1700000000,
        'chat':{'id':chat,'type':'private' if chat>0 else 'supergroup','title':'مجموعة اختبار'},
        'from':{'id':user,'is_bot':False,'first_name':'البتول' if user==1001 else 'عضو'},
        'text':text}
    if text.startswith('/'):
        message['entities']=[{'type':'bot_command','offset':0,'length':len(text.split()[0])}]
    if thread:
        message['message_thread_id']=thread
    message.update(extra)
    return {'update_id':update_id,'message':message}


async def deliver(app,payload):
    await app.process_update(Update.de_json(payload,app.bot))

