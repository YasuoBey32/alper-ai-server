"""Alper AI server: OpenAI-compatible /v1/chat/completions (streaming SSE) backed only by our own components.

Env: ALPER_API_KEY (shared secret; if set, required as 'Authorization: Bearer <key>' or 'X-Alper-Key: <key>'),
     WIKI_DB (default data/wiki.db), MODEL_PATH (model/alper.pt), TOKENIZER_PATH (model/tokenizer.json), PORT (7860)
"""
import asyncio, hmac, json, os, threading, time, uuid
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from brain import Brain
from sqlite_index import SqliteIndex
from qa import QA

API_KEY = os.environ.get('ALPER_API_KEY', '')
WIKI_DB = os.environ.get('WIKI_DB', 'data/wiki.db')
MODEL_PATH = os.environ.get('MODEL_PATH', 'model/alper.npz')
TOK_PATH = os.environ.get('TOKENIZER_PATH', 'model/tokenizer.json')
MODEL_NAME = 'alper-ai'

app = FastAPI(title='Alper AI', version='4.5', docs_url=None, redoc_url=None, openapi_url=None)
from fastapi.middleware.cors import CORSMiddleware
app.add_middleware(CORSMiddleware, allow_origins=['*'], allow_methods=['GET', 'POST', 'OPTIONS'], allow_headers=['*'])
state = {'index': None, 'lm': None, 'errors': []}


def _load():
    try:
        if os.path.exists(WIKI_DB):
            import sqlite3
            c = sqlite3.connect(f'file:{WIKI_DB}?mode=ro&immutable=1', uri=True)   # read-only: a read-write open copies the 1.6 GB file into RAM-backed storage on Render (OOM)
            has_ttl = c.execute("SELECT name FROM sqlite_master WHERE name='ttl'").fetchone()
            c.close()
            if not has_ttl:   # v4.2.1: the title table is built into the image (Dockerfile); never at startup (OOM on 512 MB)
                state['errors'].append('wiki: ttl table missing (rebuild image)')
            state['index'] = QA(SqliteIndex(WIKI_DB))
        else:
            state['errors'].append(f'wiki index missing: {WIKI_DB}')
    except Exception as e:  # pragma: no cover
        state['errors'].append(f'wiki: {e}')
    try:
        from lm import AlperLM
        state['lm'] = AlperLM(MODEL_PATH, TOK_PATH)
    except Exception as e:
        state['errors'].append(f'model: {e}')


_load()
brain = Brain(state['index'], state['lm'])


def _warm():
    # v4.2.3: touch the title index and FTS pages once so the first real questions are fast
    for q in ('Türkiye başkenti neresi', 'Bursa nüfusu kaç', 'Atatürk kimdir', 'İstanbul ne zaman fethedildi'):
        try:
            state['index'] and state['index'].answer(q)
        except Exception:
            pass


threading.Thread(target=_warm, daemon=True).start()


def _authorized(req: Request) -> bool:
    if not API_KEY:
        return True
    got = req.headers.get('x-alper-key') or ''
    auth = req.headers.get('authorization') or ''
    if auth.lower().startswith('bearer '):
        got = got or auth[7:].strip()
    return hmac.compare_digest(got.encode(), API_KEY.encode())


# v4.5 security: per-IP rate limit + request size caps (no auth key, since the public web page calls this API)
RATE_N = int(os.environ.get('ALPER_RATE_N', '20'))        # requests
RATE_WIN = float(os.environ.get('ALPER_RATE_WIN', '60'))  # per seconds, per IP
MAX_BODY = 64 * 1024        # bytes
MAX_MESSAGES = 40
MAX_CHARS = 4000            # per message
MAX_SOURCES = 8
_hits = {}
_hits_lock = threading.Lock()


def _client_ip(req: Request) -> str:
    # Render/Cloudflare put the real client first in X-Forwarded-For
    xff = req.headers.get('x-forwarded-for') or ''
    return (xff.split(',')[0].strip() or (req.client.host if req.client else '?'))[:64]


def _rate_ok(ip: str) -> bool:
    now = time.monotonic()
    with _hits_lock:
        if len(_hits) > 5000:   # bound memory
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > RATE_WIN]:
                _hits.pop(k, None)
        q = [t for t in _hits.get(ip, []) if now - t < RATE_WIN]
        if len(q) >= RATE_N:
            _hits[ip] = q
            return False
        q.append(now)
        _hits[ip] = q
        return True


@app.middleware('http')
async def _security(req: Request, call_next):
    if req.method == 'POST':
        cl = req.headers.get('content-length')
        if cl and cl.isdigit() and int(cl) > MAX_BODY:
            return _err(413, 'İstek çok büyük.', 'request_too_large')
        if not _rate_ok(_client_ip(req)):
            r = _err(429, 'Çok fazla istek. Biraz bekleyip tekrar dene.', 'rate_limited')
            r.headers['Retry-After'] = str(int(RATE_WIN))
            return r
    resp = await call_next(req)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    resp.headers['X-Frame-Options'] = 'DENY'
    return resp


def _err(status, msg, code):
    return JSONResponse({'error': {'message': msg, 'type': code, 'code': code}}, status_code=status)


@app.get('/')
@app.get('/health')
def health():
    lm = state['lm']
    return {'status': 'ok', 'name': 'Alper AI', 'version': '4.4', 'model': MODEL_NAME, 'live_wikipedia': True,
            'wiki_index': state['index'] is not None,
            'core_model': None if lm is None else {'params': lm.params, 'ctx': lm.cfg.ctx, 'layers': lm.cfg.layers, 'd': lm.cfg.d},
            'auth': bool(API_KEY), 'errors': state['errors']}


@app.get('/v1/models')
def models(req: Request):
    if not _authorized(req):
        return _err(401, 'Geçersiz ya da eksik API anahtarı.', 'invalid_api_key')
    return {'object': 'list', 'data': [{'id': MODEL_NAME, 'object': 'model', 'owned_by': 'yusuf-alper'}]}


@app.post('/v1/chat/completions')
async def chat(req: Request):
    if not _authorized(req):
        return _err(401, 'Geçersiz ya da eksik API anahtarı.', 'invalid_api_key')
    raw = await req.body()
    if len(raw) > MAX_BODY:
        return _err(413, 'İstek çok büyük.', 'request_too_large')
    try:
        body = json.loads(raw)
    except Exception:
        return _err(400, 'Geçersiz JSON.', 'invalid_request_error')
    if not isinstance(body, dict):
        return _err(400, 'Geçersiz JSON.', 'invalid_request_error')
    messages = body.get('messages') or []
    if not isinstance(messages, list) or not messages:
        return _err(400, "'messages' gerekli.", 'invalid_request_error')
    messages = [m for m in messages[-MAX_MESSAGES:] if isinstance(m, dict)]
    for m in messages:
        c = m.get('content')
        if isinstance(c, str):
            m['content'] = c[:MAX_CHARS]
        elif isinstance(c, list):
            m['content'] = [p for p in c[:20] if isinstance(p, dict)]
        else:
            m['content'] = ''
    if not messages:
        return _err(400, "'messages' gerekli.", 'invalid_request_error')
    web = body.get('alper_sources') or []
    web = web[:MAX_SOURCES] if isinstance(web, list) else []
    try:
        temp = min(2.0, max(0.0, float(body.get('temperature', 0.7) or 0.7)))
    except (TypeError, ValueError):
        temp = 0.7
    stream = bool(body.get('stream'))
    cid, created = 'chatcmpl-' + uuid.uuid4().hex[:24], int(time.time())
    ans = await _answer_fast(messages, web, temp)
    meta = {'kind': ans.kind, 'sources': ans.sources}

    if not stream:
        text = ans.text if ans.stream is None else ''.join(ans.stream(None)) + (ans.text or '')
        return {'id': cid, 'object': 'chat.completion', 'created': created, 'model': MODEL_NAME, 'alper': meta,
                'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}}

    def chunk(delta, finish=None, extra=None):
        d = {'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': MODEL_NAME,
             'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
        if extra:
            d.update(extra)
        return 'data: ' + json.dumps(d, ensure_ascii=False) + '\n\n'

    async def gen():
        yield chunk({'role': 'assistant', 'content': ''}, extra={'alper': meta})
        if ans.stream is None:
            # fixed text: stream it word by word so the client shows the same typing effect
            for piece in _pieces(ans.text or ''):
                if await req.is_disconnected():
                    return
                yield chunk({'content': piece})
                await asyncio.sleep(0.004)
        else:
            cancel = threading.Event()
            q: asyncio.Queue = asyncio.Queue()
            loop = asyncio.get_running_loop()

            def work():
                try:
                    for d in ans.stream(cancel):
                        loop.call_soon_threadsafe(q.put_nowait, d)
                except Exception as e:  # pragma: no cover
                    loop.call_soon_threadsafe(q.put_nowait, f'\n\n(Hata: {e})')
                loop.call_soon_threadsafe(q.put_nowait, None)

            threading.Thread(target=work, daemon=True).start()
            while True:
                d = await q.get()
                if d is None:
                    break
                if await req.is_disconnected():
                    cancel.set(); return
                yield chunk({'content': d})
            if ans.text:
                yield chunk({'content': ans.text})
        yield chunk({}, finish='stop')
        yield 'data: [DONE]\n\n'

    return StreamingResponse(gen(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


_FULL_LOCK = threading.Lock()
BUDGET = float(os.environ.get('ALPER_BUDGET', '3.0'))   # v4.2.2: every answer starts within ~3 s


async def _answer_fast(messages, web, temp):
    """Run the full pipeline, and in parallel a quick live-Wikipedia lookup. If the full pipeline is not done
    within BUDGET seconds, answer with the quick result (or an honest 'not sure') instead of making the user wait."""
    import live as livekb
    from brain import Answer, _text, rewrite
    from brain import classify
    _u = [m for m in messages if m.get('role') == 'user']
    if _u and classify(_text(_u[-1].get('content'))) in ('math', 'greet', 'thanks', 'time', 'identity'):
        return await asyncio.to_thread(brain.answer, messages, web, temp)   # v4.3.4: cheap answers never wait for the heavy lock

    # v4.4: live data (TCMB exchange rates, open-meteo weather) — keyword-gated, so other questions skip it instantly
    if _u:
        import smart
        try:
            r = await asyncio.wait_for(asyncio.to_thread(smart.answer_live, _text(_u[-1].get('content'))), 3.0)
        except Exception:
            r = None
        if r:
            return Answer('live' if r['kind'] == 'live' else 'unsure', r['text'], r.get('sources') or [])

    def _full():   # v4.3.3: one heavy pipeline at a time (a timed-out one keeps running; stacking them OOMs 512 MB)
        if not _FULL_LOCK.acquire(blocking=False):
            raise RuntimeError('busy')
        try:
            return brain.answer(messages, web, temp)
        finally:
            _FULL_LOCK.release()
    full = asyncio.ensure_future(asyncio.to_thread(_full))
    users = [m for m in messages if m.get('role') == 'user']
    q = rewrite(_text(users[-1].get('content'))) if users else ''
    quick = asyncio.ensure_future(asyncio.to_thread(lambda: livekb.infobox_fact(q) or livekb.lookup(q))) if q else None
    t0 = time.monotonic()
    try:
        return await asyncio.wait_for(asyncio.shield(full), BUDGET)
    except asyncio.TimeoutError:
        pass
    except Exception:
        full = None
    hit = None
    if quick is not None:
        try:
            hit = await asyncio.wait_for(asyncio.shield(quick), max(0.3, 4.4 - (time.monotonic() - t0)))   # v4.3.2: hard cap ~4.5 s
        except Exception:
            hit = None
    if hit:
        return Answer('wiki', hit['text'], hit['sources'])
    from brain import classify
    if q and classify(q) == 'creative':
        return Answer('unsure', 'Şiir, hikâye gibi serbest metinlerde henüz iyi değilim: kendi küçük modelim hâlâ gelişiyor ve '
                                'saçma bir şey yazmak yerine dürüst olmayı tercih ediyorum. Bilgi sorularında çok daha iyiyim.')
    return Answer('unsure', 'Bundan emin değilim. Bu soruyu birkaç saniyede kaynaklarımda doğrulayamadım; '
                            'soruyu biraz daha açık yazarsan (örneğin "Bursa nüfusu kaç") daha hızlı bulurum.')


def _pieces(t):
    import re
    return re.findall(r'\S+\s*|\s+', t)


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='0.0.0.0', port=int(os.environ.get('PORT', '7860')))
