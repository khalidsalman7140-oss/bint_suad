"""PostgreSQL persistence, bounded private context, durable webhook inbox."""
import json
import asyncpg

SCHEMA = '''
CREATE TABLE IF NOT EXISTS schema_version(version integer PRIMARY KEY);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS chats(
 id bigint PRIMARY KEY, title text NOT NULL, kind text NOT NULL,
 active boolean NOT NULL DEFAULT true, welcome boolean NOT NULL DEFAULT true,
 ai boolean NOT NULL DEFAULT true, interaction text NOT NULL DEFAULT 'quiet',
 channel_ai boolean NOT NULL DEFAULT false,
 created_at timestamptz NOT NULL DEFAULT now(),
 CHECK (interaction IN ('quiet','balanced','active'))
);
CREATE TABLE IF NOT EXISTS participants(
 chat_id bigint NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
 user_id bigint NOT NULL, seen_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(chat_id,user_id)
);
CREATE TABLE IF NOT EXISTS context_messages(
 id bigserial PRIMARY KEY, chat_id bigint NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
 thread_id bigint NOT NULL, user_id bigint NOT NULL,
 role text NOT NULL CHECK(role IN ('user','assistant')), content text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS context_lookup ON context_messages(chat_id,thread_id,user_id,id);
CREATE TABLE IF NOT EXISTS inbox(
 update_id bigint PRIMARY KEY, payload jsonb, state text NOT NULL DEFAULT 'pending',
 attempts integer NOT NULL DEFAULT 0, available_at timestamptz NOT NULL DEFAULT now(),
 received_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
 CHECK(state IN ('pending','processing','done','dead'))
);
CREATE INDEX IF NOT EXISTS inbox_pending ON inbox(state,available_at,update_id);
CREATE TABLE IF NOT EXISTS metrics(key text PRIMARY KEY, value bigint NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS error_events(
 id bigserial PRIMARY KEY, code text NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS welcome_events(
 chat_id bigint NOT NULL, user_id bigint NOT NULL,
 sent_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(chat_id,user_id)
);
CREATE TABLE IF NOT EXISTS rate_limits(
 scope text NOT NULL, bucket bigint NOT NULL, hits integer NOT NULL DEFAULT 0,
 expires_at timestamptz NOT NULL DEFAULT now()+interval '2 hours',
 PRIMARY KEY(scope,bucket)
);
CREATE TABLE IF NOT EXISTS outgoing(
 chat_id bigint NOT NULL, message_id bigint NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(chat_id,message_id)
);
'''


class Store:
    def __init__(self, dsn):
        self.dsn = dsn
        self.pool = None

    async def open(self):
        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=5,
                                             command_timeout=15)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # Coordinate concurrent deploy schema initialization independently of bot lock.
                await conn.execute('SELECT pg_advisory_xact_lock(723614812)')
                await conn.execute(SCHEMA)

    async def close(self):
        if self.pool:
            await self.pool.close()

    async def chat(self, chat):
        await self.pool.execute('''INSERT INTO chats(id,title,kind) VALUES($1,$2,$3)
            ON CONFLICT(id) DO UPDATE SET title=excluded.title,kind=excluded.kind''',
            chat.id, (chat.title or 'Private')[:200], str(chat.type))
        return dict(await self.pool.fetchrow('SELECT * FROM chats WHERE id=$1', chat.id))

    async def set_chat(self, chat_id, **changes):
        allowed = {'active','welcome','ai','interaction','channel_ai'}
        if not changes or not changes.keys() <= allowed:
            raise ValueError('Unsupported settings')
        if 'interaction' in changes and changes['interaction'] not in ('quiet','balanced','active'):
            raise ValueError('Unsupported interaction level')
        sql = ','.join(f'{key}=${i+2}' for i,key in enumerate(changes))
        await self.pool.execute(f'UPDATE chats SET {sql} WHERE id=$1',chat_id,*changes.values())

    async def touch_user(self, chat_id, user_id):
        await self.pool.execute('''INSERT INTO participants(chat_id,user_id) VALUES($1,$2)
        ON CONFLICT(chat_id,user_id) DO UPDATE SET seen_at=now()''',chat_id,user_id)

    async def increment(self, key, amount=1):
        await self.pool.execute('''INSERT INTO metrics(key,value) VALUES($1,$2)
        ON CONFLICT(key) DO UPDATE SET value=metrics.value+excluded.value''',key,amount)

    async def error(self, code):
        # Only internal codes/class names; never exception messages, request bodies or keys.
        await self.pool.execute('INSERT INTO error_events(code) VALUES($1)',code[:100])

    async def history(self, chat_id, thread_id, user_id, limit, ttl):
        rows = await self.pool.fetch('''SELECT role,content FROM (
            SELECT id,role,content FROM context_messages
            WHERE chat_id=$1 AND thread_id=$2 AND user_id=$3
            AND created_at > now()-($5 * interval '1 hour')
            ORDER BY id DESC LIMIT $4) recent ORDER BY id''',
            chat_id,thread_id,user_id,limit,ttl)
        return [dict(r) for r in rows]

    async def remember(self, chat_id, thread_id, user_id, user_text, answer, limit):
        async with self.pool.acquire() as c:
            async with c.transaction():
                await c.executemany('''INSERT INTO context_messages
                (chat_id,thread_id,user_id,role,content) VALUES($1,$2,$3,$4,$5)''',
                [(chat_id,thread_id,user_id,'user',user_text),
                 (chat_id,thread_id,user_id,'assistant',answer)])
                await c.execute('''DELETE FROM context_messages WHERE chat_id=$1 AND thread_id=$2
                AND user_id=$3 AND id NOT IN (SELECT id FROM context_messages
                WHERE chat_id=$1 AND thread_id=$2 AND user_id=$3 ORDER BY id DESC LIMIT $4)''',
                chat_id,thread_id,user_id,limit)

    async def clear(self, chat_id, user_id=None):
        if user_id is None:
            await self.pool.execute('DELETE FROM context_messages WHERE chat_id=$1',chat_id)
        else:
            await self.pool.execute('DELETE FROM context_messages WHERE chat_id=$1 AND user_id=$2',
                                    chat_id,user_id)

    async def permit(self, scope, seconds, max_hits=1):
        # Fixed-window rate limit survives restarts. Exact boundary can admit a short burst.
        row = await self.pool.fetchval('''INSERT INTO rate_limits(scope,bucket,hits,expires_at)
            VALUES($1,floor(extract(epoch from now())/$2::numeric)::bigint,1,
                   now()+($2::numeric * interval '1 second'))
            ON CONFLICT(scope,bucket) DO UPDATE SET hits=rate_limits.hits+1
            WHERE rate_limits.hits < $3 RETURNING hits''',scope,seconds,max_hits)
        return row is not None

    async def welcome_claim(self, chat_id, user_id):
        # Both new_chat_members and chat_member can describe the same join.
        value = await self.pool.fetchval('''INSERT INTO welcome_events(chat_id,user_id)
        VALUES($1,$2) ON CONFLICT(chat_id,user_id) DO UPDATE SET sent_at=now()
        WHERE welcome_events.sent_at < now()-interval '60 seconds' RETURNING user_id''',
        chat_id,user_id)
        return value is not None

    async def enqueue(self, update_id, payload):
        result = await self.pool.execute('''INSERT INTO inbox(update_id,payload)
            VALUES($1,$2::jsonb) ON CONFLICT DO NOTHING''',update_id,json.dumps(payload))
        return result.endswith('1')

    async def recover(self):
        # Called only by the singleton leader after a crash or rolling deployment.
        await self.pool.execute("UPDATE inbox SET state='pending' WHERE state='processing'")

    async def take(self):
        row = await self.pool.fetchrow('''UPDATE inbox SET state='processing',attempts=attempts+1
        WHERE update_id=(SELECT update_id FROM inbox
        WHERE state='pending' AND available_at<=now() ORDER BY update_id
        FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *''')
        if row:
            result = dict(row)
            if isinstance(result['payload'],str):
                result['payload'] = json.loads(result['payload'])
            return result

    async def finish(self, update_id, retry=False):
        if retry:
            await self.pool.execute('''UPDATE inbox SET
            state=CASE WHEN attempts>=5 THEN 'dead' ELSE 'pending' END,
            available_at=now()+(least(60,power(2,attempts)::int) * interval '1 second'),
            payload=CASE WHEN attempts>=5 THEN NULL ELSE payload END,
            finished_at=CASE WHEN attempts>=5 THEN now() ELSE NULL END
            WHERE update_id=$1''',update_id)
        else:
            await self.pool.execute("UPDATE inbox SET state='done',payload=NULL,finished_at=now() WHERE update_id=$1",update_id)

    async def cleanup(self, ttl):
        await self.pool.execute("DELETE FROM context_messages WHERE created_at<now()-($1 * interval '1 hour')",ttl)
        await self.pool.execute("DELETE FROM participants WHERE seen_at<now()-interval '30 days'")
        await self.pool.execute("DELETE FROM rate_limits WHERE expires_at<now()")
        await self.pool.execute("DELETE FROM outgoing WHERE created_at<now()-interval '1 day'")
        await self.pool.execute("DELETE FROM welcome_events WHERE sent_at<now()-interval '1 day'")
        await self.pool.execute("UPDATE inbox SET payload=NULL,state='dead',finished_at=now() WHERE state IN ('pending','processing') AND received_at<now()-interval '1 day'")
        await self.pool.execute("DELETE FROM inbox WHERE finished_at<now()-interval '7 days'")
        await self.pool.execute("DELETE FROM error_events WHERE created_at<now()-interval '7 days'")

    async def dashboard(self):
        chats = await self.pool.fetch('SELECT id,title,kind,active,welcome,ai,interaction,channel_ai FROM chats ORDER BY created_at DESC LIMIT 200')
        stats = await self.pool.fetchrow('''SELECT
            (SELECT count(*) FROM chats WHERE active AND kind IN ('group','supergroup')) AS groups,
            (SELECT count(*) FROM chats WHERE active AND kind='channel') AS channels,
            (SELECT count(DISTINCT user_id) FROM participants) AS users_30d,
            (SELECT count(*) FROM inbox WHERE state IN ('pending','processing')) AS queued,
            (SELECT count(*) FROM inbox WHERE state='dead') AS dead''')
        metrics = {r['key']:r['value'] for r in await self.pool.fetch('SELECT * FROM metrics')}
        errors = await self.pool.fetch('SELECT id,code,created_at FROM error_events ORDER BY id DESC LIMIT 30')
        return {'stats':dict(stats),'metrics':metrics,'chats':[dict(x) for x in chats],
                'errors':[{'id':x['id'],'code':x['code'],'at':x['created_at'].isoformat()} for x in errors]}
