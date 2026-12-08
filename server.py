import io,os,json,re,urllib.request,urllib.parse,urllib.error,uuid,hmac,time,sqlite3,secrets,hashlib,threading,html
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from contextlib import contextmanager
from decimal import Decimal
TOKEN=os.getenv('AVC_TOKEN',''); ADMIN=os.getenv('ADMIN_KEY',''); SHOP=os.getenv('LAVA_SHOP_ID',''); KEY=os.getenv('LAVA_SECRET_KEY',''); HOOK=os.getenv('LAVA_WEBHOOK_KEY',''); BASE=os.getenv('PUBLIC_URL','').rstrip('/')
LIVE=os.getenv('ENABLE_PAYMENTS')=='1' and all((SHOP,KEY,HOOK,BASE,TOKEN,ADMIN)) and BASE.startswith('https://')
DB=Path(os.getenv('DATA_DIR','/data'))/'vh_launch.sqlite3'; PRICE={'standard':349,'premium':999,'maximum':1490}; LIMIT=200
BLOCKS='gibdd,decode,score,accidents,europrotocol,hidden_damage,pledge,elpts,probeg,taxi,taxi_plate,sharing,sharing_vin,nomerogram,service,lizing,customs,customs_fts,offers,price,fines_gis'
PATTERNS={'vin':r'[A-HJ-NPR-Z0-9]{17}','plate':r'[АВЕКМНОРСТУХABEKMHOPCTYX][0-9]{3}[АВЕКМНОРСТУХABEKMHOPCTYX]{2}[0-9]{2,3}','body':r'[A-Z0-9-]{4,32}'}
@contextmanager
def db():
 c=sqlite3.connect(DB,timeout=15); c.row_factory=sqlite3.Row
 try:
  with c: yield c
 finally: c.close()
def init():
 DB.parent.mkdir(parents=True,exist_ok=True)
 with db() as c:
  c.executescript('''CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, login TEXT UNIQUE, salt TEXT, pw TEXT); CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, uid TEXT, expiry INTEGER); CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, uid TEXT, kind TEXT, number TEXT, tier TEXT, price INTEGER, status TEXT, created INTEGER, invoice TEXT, url TEXT, rid TEXT, report TEXT, foreign_json TEXT DEFAULT '{}', cost REAL DEFAULT 0, note TEXT DEFAULT '', updated INTEGER DEFAULT 0);''')
  c.execute('CREATE TABLE IF NOT EXISTS recovery(uid TEXT PRIMARY KEY, code TEXT NOT NULL)')
  c.execute("UPDATE orders SET status='review',note='Прервано при перезапуске; сверить запросы и списания' WHERE status IN ('submitting','foreign_submitting','invoice_creating')")
def digest(s): return hashlib.sha256(s.encode()).hexdigest()
def password(p,s): return hashlib.scrypt(p.encode(),salt=bytes.fromhex(s),n=16384,r=8,p=1).hex()
def request(url,params=None,headers=None):
 req=urllib.request.Request(url,data=params,headers=headers or {})
 try:
  with urllib.request.urlopen(req,timeout=35) as f: return json.load(f)
 except urllib.error.HTTPError as e:
  try: return json.load(e)
  except Exception: raise RuntimeError('HTTP '+str(e.code))
def avc(path,query=None,payload=None,idem=None):
 if not TOKEN: raise RuntimeError('AVC_TOKEN отсутствует')
 url='https://api.avtovincod.ru'+path+('?' + urllib.parse.urlencode(query) if query else '')
 h={'Authorization':'Bearer '+TOKEN,'Accept':'application/json','Content-Type':'application/json'}
 if idem: h['Idempotency-Key']=idem
 return request(url,json.dumps(payload).encode() if payload is not None else None,h)
def lava(path,payload):
 body=json.dumps(dict(payload,shopId=SHOP),separators=(',',':')).encode(); signature=hmac.new(KEY.encode(),body,hashlib.sha256).hexdigest()
 d=request('https://api.lava.ru/business/invoice/'+path,body,{'Signature':signature,'Accept':'application/json','Content-Type':'application/json'})
 if d.get('status_check') is not True or not isinstance(d.get('data'),dict): raise RuntimeError('LAVA не подтвердила запрос')
 return d['data']
def getorder(oid):
 with db() as c: return c.execute('SELECT * FROM orders WHERE id=?',(oid,)).fetchone()
def update(oid,**fields):
 fields['updated']=int(time.time())
 with db() as c: c.execute('UPDATE orders SET '+','.join(k+'=?' for k in fields)+' WHERE id=?',(*fields.values(),oid))
def claim(oid,old,new):
 with db() as c: return c.execute('UPDATE orders SET status=?,updated=? WHERE id=? AND status=?',(new,int(time.time()),oid,old)).rowcount==1
def paycheck(o):
 d=lava('status',{'invoiceId':o['invoice']})
 if d.get('status')!='success': return
 # Fail closed if provider does not return the expected order, amount and invoice identifiers.
 if str(d.get('id',d.get('invoiceId','')))!=o['invoice'] or str(d.get('orderId',d.get('order_id','')))!=o['id'] or Decimal(str(d.get('sum',d.get('amount','-1'))))!=Decimal(o['price']):
  update(o['id'],status='review',note='Платёж требует сверки реквизитов'); return
 claim(o['id'],'awaiting_payment','paid')
SAFE=set('make brand model year color bodytype enginetype enginepower power mileage probeg date startdate enddate registrationdate accidentdate accidenttype damages damage region istaxi iscarsharing found count price amount currency vin licenseplate records history periods items data vehicle registration accidents restrictions pledges photos success'.split())
def clean(x):
 if isinstance(x,dict): return {k:clean(v) for k,v in x.items() if k.lower().replace('_','') in SAFE}
 if isinstance(x,list): return [clean(v) for v in x[:500] if isinstance(v,dict)]
 if isinstance(x,(int,float,bool)) or x is None: return x
 if isinstance(x,str): return x[:250] if not re.search(r'(?i)https?://|@|[+]?\d[\d ()-]{9,}\d',x) else '[скрыто]'
 return None
def save_report(o,d):
 if d.get('success')!=1 or not re.fullmatch(r'rp_[a-zA-Z0-9]{24}',str(d.get('id',''))): raise RuntimeError('Поставщик не подтвердил отчёт')
 status=d.get('status'); ids=d.get('identifiers') or {}; vin=(ids.get('vin') or {}).get('value') or (o['number'] if o['kind']=='vin' else '')
 report={'vin':vin,'blocks':[{'name':b.get('name',b.get('code')),'status':b.get('status'),'data':clean(b.get('data',{}))} for b in d.get('blocks',[])]}
 nextstatus='running' if status=='running' else ('ready' if o['tier']=='standard' else 'foreign_pending') if status=='done' else 'review'
 if status=='done' and not any(b['status'] in ('done','not_found') for b in report['blocks']): nextstatus='review'
 update(o['id'],rid=d['id'],status=nextstatus,report=json.dumps(report,ensure_ascii=False),cost=float((d.get('cost') or {}).get('charged',0)))
def foreign(o):
 state=json.loads(o['foreign_json']); vin=json.loads(o['report']).get('vin',''); methods=['/auction-lots']+(['/usa-history'] if o['tier']=='maximum' else [])
 if not re.fullmatch(PATTERNS['vin'],vin): update(o['id'],status='review',note='Для зарубежного отчёта нужен VIN'); return
 for method in methods:
  entry=state.get(method,{})
  if entry.get('status') in ('done','not_found'): continue
  if entry.get('task'):
   d=avc(method,{'task':entry['task']})
  else:
   if not claim(o['id'],'foreign_pending','foreign_submitting'): return
   d=avc(method,{'vin':vin})
  if d.get('code')=='NOT_AVAILABLE': state[method]={'status':'not_found'}
  elif d.get('success')==1 and d.get('status')=='done':
   files=[]
   for f in (d.get('report') or {}).get('files',[]):
    url=str(f.get('url','')); u=urllib.parse.urlsplit(url)
    if u.scheme=='https' and u.netloc=='api.avtovincod.ru' and u.path.startswith('/vv-file/'): files.append({'name':str(f.get('name','Файл отчёта'))[:120],'url':url})
   if not files: raise RuntimeError('Зарубежный отчёт без файлов')
   state[method]={'status':'done','files':files,'charged':(d.get('billing') or {}).get('charged',0)}
  elif d.get('success')==1 and d.get('taskId') and d.get('status')=='processing': state[method]={'status':'processing','task':str(d['taskId'])}
  else: raise RuntimeError('Зарубежный источник не подтвердил запрос')
  update(o['id'],foreign_json=json.dumps(state,ensure_ascii=False),status='foreign_pending'); return
 # Missing paid extras require review rather than silently delivering a lower tier.
 update(o['id'],status='ready' if all(state[m]['status']=='done' for m in methods) else 'review',note='Зарубежные данные отсутствуют; согласовать замену или возврат' if any(state[m]['status']=='not_found' for m in methods) else '')
def worker():
 while True:
  try:
   with db() as c: rows=c.execute("SELECT * FROM orders WHERE status IN ('paid','running','foreign_pending','awaiting_payment') AND updated<? ORDER BY updated LIMIT 20",(int(time.time())-30,)).fetchall()
   for o in rows:
    oid=o['id']; update(oid)
    try:
     if o['status']=='awaiting_payment' and LIVE: paycheck(o)
     elif o['status']=='paid' and claim(oid,'paid','submitting'):
      payload={o['kind']:o['number'],'blocks':BLOCKS+(',accidents_rt' if o['tier']!='standard' else ''),'fit':0,'max_cost':LIMIT,'wait':0}
      save_report(o,avc('/report',payload=payload,idem='vh-'+oid))
     elif o['status']=='running': save_report(o,avc('/report',{'id':o['rid'],'wait':0}))
     elif o['status']=='foreign_pending': foreign(o)
    except Exception:
     if getorder(oid)['status'] in ('submitting','foreign_submitting'): update(oid,status='review',note='Неясный результат запроса; сверить списания перед повтором')
     else: update(oid,note='Источник временно недоступен; проверка будет повторена')
  except Exception: pass
  time.sleep(5)
def pdf_report(o):
 from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
 from reportlab.lib.styles import ParagraphStyle
 from reportlab.lib.colors import HexColor
 from reportlab.pdfbase import pdfmetrics
 from reportlab.pdfbase.ttfonts import TTFont
 pdfmetrics.registerFont(TTFont('VH','/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'))
 styles={k:ParagraphStyle(k,fontName='VH',fontSize=size,leading=size*1.5,textColor=HexColor(color),spaceAfter=6,wordWrap='CJK') for k,size,color in [('title',24,'#12684d'),('head',13,'#12684d'),('body',10,'#18282f')]}
 buf=io.BytesIO(); story=[]
 def add(t,k='body'): story.append(Paragraph(html.escape(str(t)),styles[k]))
 def walk(v,prefix=''):
  if isinstance(v,dict):
   for k,x in v.items():
    if k!='success': walk(x,prefix+str(k)+': ')
  elif isinstance(v,list):
   for i,x in enumerate(v): walk(x,prefix+str(i+1)+'. ')
  elif v is not None: add(prefix+str(v))
 add('VINHUNTER','title'); add('Отчёт об истории автомобиля','head'); add(o['number']+' / '+o['tier'].upper()); add('Номер заказа: '+o['id']); add('Отсутствие записей не гарантирует отсутствие событий.');
 labels={'done':'Выполнено','not_found':'Записей нет','failed':'Ошибка источника','skipped':'Не проверено','cancelled':'Отменено'}
 for b in json.loads(o['report'])['blocks']:
  add(str(b['name'])+' — '+labels.get(b['status'],str(b['status'])),'head'); walk(b.get('data',{}))
 if json.loads(o['foreign_json']): add('Зарубежные документы доступны отдельно в личном кабинете.','head')
 SimpleDocTemplate(buf,title='VINHUNTER',author='VINHUNTER').build(story); return buf.getvalue()

class H(BaseHTTPRequestHandler):
 def log_message(self,*a): pass
 def reply(self,status,data,ctype='application/json; charset=utf-8',cookie=None):
  b=json.dumps(data,ensure_ascii=False).encode() if ctype.startswith('application/json') else data
  self.send_response(status); self.send_header('Content-Type',ctype); self.send_header('Content-Length',str(len(b))); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Referrer-Policy','no-referrer'); self.send_header('X-Frame-Options','DENY')
  if cookie: self.send_header('Set-Cookie',cookie)
  self.end_headers(); self.wfile.write(b)
 def admin(self): return bool(ADMIN) and hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+ADMIN)
 def session(self):
  m=re.search(r'(?:^|;\s*)vh=([a-zA-Z0-9_-]+)',self.headers.get('Cookie','')); return digest(m[1]) if m else ''
 def uid(self):
  with db() as c: r=c.execute('SELECT uid FROM sessions WHERE token=? AND expiry>?',(self.session(),int(time.time()))).fetchone()
  return r['uid'] if r else None
 def do_GET(self):
  p=urllib.parse.urlsplit(self.path).path
  if p in ('/','/index.html'): return self.reply(200,Path(__file__).with_name('index.html').read_bytes(),'text/html; charset=utf-8')
  if p.startswith('/api/pdf/'):
   o=getorder(p.rsplit('/',1)[-1]); uid=self.uid()
   if not uid or not o or o['uid']!=uid or o['status']!='ready': return self.reply(404,{'error':'Отчёт недоступен'})
   try: return self.reply(200,pdf_report(o),'application/pdf')
   except Exception: return self.reply(500,{'error':'Не удалось сформировать PDF'})
  if p=='/api/health': return self.reply(200,{'payments':bool(LIVE),'account':bool(self.uid())})
  if p=='/api/orders' and self.uid():
   with db() as c: return self.reply(200,[dict(r) for r in c.execute('SELECT id,number,tier,price,status,created,note,url FROM orders WHERE uid=? ORDER BY created DESC LIMIT 100',(self.uid(),))])
  if p=='/api/admin/orders' and self.admin():
   with db() as c: return self.reply(200,[dict(r) for r in c.execute('SELECT id,number,tier,price,status,cost,note FROM orders ORDER BY created DESC LIMIT 100')])
  return self.reply(404,{'error':'Не найдено'})
 def do_POST(self):
  p=urllib.parse.urlsplit(self.path).path
  try:
   n=int(self.headers.get('Content-Length','0')); assert 0<n<=16384; raw=self.rfile.read(n); b=json.loads(raw); assert isinstance(b,dict)
  except Exception: return self.reply(400,{'error':'Некорректный запрос'})
  try:
   if p=='/api/lava/hook':
    if not LIVE or not hmac.compare_digest(self.headers.get('Signature',''),hmac.new(HOOK.encode(),raw,hashlib.sha256).hexdigest()): return self.reply(403,{'error':'Подпись неверна'})
    # Worker independently verifies payment via authenticated status endpoint.
    return self.reply(200,{'ok':True})
   if p=='/api/recover':
    login=str(b.get('login','')).strip().lower(); code=str(b.get('code','')); pw=str(b.get('password',''))
    if not 12<=len(pw)<=128: return self.reply(400,{'error':'Пароль 12–128 символов'})
    with db() as c:
     c.execute('BEGIN IMMEDIATE'); u=c.execute('SELECT users.id,recovery.code FROM users JOIN recovery ON users.id=recovery.uid WHERE login=?',(login,)).fetchone()
     if not u or not hmac.compare_digest(u['code'],digest(code)): return self.reply(403,{'error':'Неверный логин или код'})
     salt=secrets.token_hex(16); new=secrets.token_urlsafe(24)
     c.execute('UPDATE users SET salt=?,pw=? WHERE id=?',(salt,password(pw,salt),u['id'])); c.execute('UPDATE recovery SET code=? WHERE uid=?',(digest(new),u['id'])); c.execute('DELETE FROM sessions WHERE uid=?',(u['id'],))
    return self.reply(200,{'recovery_code':new})
   if p=='/api/recovery-code':
    uid=self.uid(); pw=str(b.get('password',''))
    if not uid or not 12<=len(pw)<=128: return self.reply(403,{'error':'Требуется пароль'})
    with db() as c:
     u=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
     if not hmac.compare_digest(u['pw'],password(pw,u['salt'])): return self.reply(403,{'error':'Неверный пароль'})
     new=secrets.token_urlsafe(24); c.execute('INSERT OR REPLACE INTO recovery VALUES (?,?)',(uid,digest(new)))
    return self.reply(200,{'recovery_code':new})
   if p in ('/api/register','/api/login'):
    login=str(b.get('login','')).strip().lower(); pw=str(b.get('password',''))
    if not re.fullmatch(r'[a-z0-9_.-]{4,40}',login) or not 12<=len(pw)<=128: return self.reply(400,{'error':'Логин 4–40 латинских символов, пароль 12–128 символов'})
    new=None
    with db() as c:
     if p.endswith('register'):
      salt=secrets.token_hex(16); uid=uuid.uuid4().hex
      try: c.execute('INSERT INTO users VALUES (?,?,?,?)',(uid,login,salt,password(pw,salt)))
      except sqlite3.IntegrityError: return self.reply(409,{'error':'Логин занят'})
      new=secrets.token_urlsafe(24); c.execute('INSERT INTO recovery VALUES (?,?)',(uid,digest(new)))
     else:
      r=c.execute('SELECT * FROM users WHERE login=?',(login,)).fetchone()
      if not r or not hmac.compare_digest(r['pw'],password(pw,r['salt'])): return self.reply(403,{'error':'Неверный логин или пароль'})
      uid=r['id']
     s=secrets.token_urlsafe(32); c.execute('INSERT INTO sessions VALUES (?,?,?)',(digest(s),uid,int(time.time())+86400*7))
    return self.reply(200,{'ok':True,'recovery_code':new},cookie='vh='+s+'; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=604800')
   if p=='/api/logout':
    with db() as c: c.execute('DELETE FROM sessions WHERE token=?',(self.session(),))
    return self.reply(200,{'ok':True},cookie='vh=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0')
   if p=='/api/orders':
    uid=self.uid(); k=b.get('kind'); v=str(b.get('number','')).strip().upper(); tier=b.get('tier')
    if not uid: return self.reply(401,{'error':'Войдите в личный кабинет'})
    if k not in PATTERNS or not re.fullmatch(PATTERNS[k],v) or v=='X7TEST00000000001' or tier not in PRICE or (tier!='standard' and k!='vin'): return self.reply(400,{'error':'Введите корректный номер; зарубежные тарифы только по VIN'})
    oid=uuid.uuid4().hex
    with db() as c:
     if c.execute("SELECT count(*) FROM orders WHERE uid=? AND status IN ('pending','awaiting_payment','invoice_creating')",(uid,)).fetchone()[0]>=10: return self.reply(429,{'error':'Слишком много открытых заказов'})
     c.execute('INSERT INTO orders(id,uid,kind,number,tier,price,status,created,updated) VALUES(?,?,?,?,?,?,?,?,?)',(oid,uid,k,v,tier,PRICE[tier],'pending',int(time.time()),int(time.time())))
    return self.reply(201,{'id':oid,'status':'pending','price':PRICE[tier]})
   o=getorder(str(b.get('id','')))
   if not o or (not self.admin() and o['uid']!=self.uid()): return self.reply(404,{'error':'Заказ не найден'})
   if p=='/api/order':
    d={k:o[k] for k in ('id','number','tier','price','status','note','url')}; d['report']=json.loads(o['report']) if o['status']=='ready' and o['report'] else None; d['foreign']=json.loads(o['foreign_json']) if o['status']=='ready' else {}; return self.reply(200,d)
   if p=='/api/pay':
    if not LIVE: return self.reply(503,{'error':'Оплата ещё не подключена'})
    if o['status']=='awaiting_payment' and o['url']: return self.reply(200,{'url':o['url']})
    if not claim(o['id'],'pending','invoice_creating'): return self.reply(409,{'error':'Заказ уже обрабатывается'})
    try:
     d=lava('create',{'sum':o['price'],'orderId':o['id'],'hookUrl':BASE+'/api/lava/hook','successUrl':BASE+'/','failUrl':BASE+'/'})
     inv=str(d.get('id',d.get('invoiceId',''))); url=str(d.get('url','')); u=urllib.parse.urlsplit(url)
     if not inv or u.scheme!='https' or not u.hostname or not (u.hostname=='lava.ru' or u.hostname.endswith('.lava.ru')): raise RuntimeError('Неверные реквизиты счёта')
     update(o['id'],invoice=inv,url=url,status='awaiting_payment'); return self.reply(200,{'url':url})
    except Exception: update(o['id'],status='review',note='Счёт требует ручной сверки'); return self.reply(502,{'error':'Счёт не подтверждён'})
   if p=='/api/refund-request':
    if not o['invoice'] or o['status'] not in ('ready','review','refund_requested'): return self.reply(409,{'error':'Возврат требует проверки оплаченного заказа'})
    if o['status']!='refund_requested': claim(o['id'],o['status'],'refund_requested')
    return self.reply(200,{'ok':True})
   if p=='/api/admin/refund-confirm' and self.admin() and b.get('confirm') is True:
    if not o['invoice'] or o['status']!='refund_requested': return self.reply(409,{'error':'Нет заявки на возврат'})
    reference=str(b.get('reference','')).strip()
    if not reference or len(reference)>120: return self.reply(400,{'error':'Укажите номер подтверждённого возврата в LAVA'})
    with db() as c: c.execute("UPDATE orders SET status='refunded',note=?,updated=? WHERE id=? AND status='refund_requested'",('Возврат подтверждён администратором: '+reference,int(time.time()),o['id']))
    return self.reply(200,{'ok':True})
   if p=='/api/admin/run'  and self.admin() and b.get('confirm') is True:
    if o['tier']!='standard': return self.reply(400,{'error':'Ручной запуск только STANDARD'})
    if not claim(o['id'],'pending','paid'): return self.reply(409,{'error':'Заказ уже обрабатывается'})
    return self.reply(200,{'ok':True})
   return self.reply(404,{'error':'Не найдено'})
  except Exception: return self.reply(502,{'error':'Операция не выполнена'})
if __name__=='__main__':
 init(); threading.Thread(target=worker,daemon=True).start(); ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','80'))),H).serve_forever()
