import base64, datetime, hashlib, hmac, json, os, random, sqlite3, time
from urllib.parse import parse_qsl
from flask import Flask, Response, g, jsonify, request

DB = os.environ.get("ARCADE_DB", "arcade.db")
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2_000_000
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TURSO_URL = os.environ.get("TURSO_DATABASE_URL", "").strip()
TURSO_AUTH = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
USE_TURSO = bool(TURSO_URL and TURSO_AUTH)  # otherwise fall back to the local SQLite file


class Row:
    """Result row that works like sqlite3.Row: row[0], row["name"], dict(row)."""

    def __init__(self, cols, vals):
        self._c, self._v = cols, vals

    def __getitem__(self, k):
        return self._v[self._c.index(k) if isinstance(k, str) else k]

    def __iter__(self):
        return iter(self._v)

    def __len__(self):
        return len(self._v)

    def keys(self):
        return list(self._c)


class Cursor:
    def __init__(self, rows, lastrowid):
        self.rows, self.lastrowid = rows, lastrowid

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)

    def __iter__(self):
        return iter(self.rows)


class Turso:
    """Minimal sqlite3-style connection over Turso's HTTP API (every statement commits at once)."""
    _http = None

    def __init__(self):
        import requests
        if Turso._http is None:
            Turso._http = requests.Session()
        self.url = TURSO_URL.replace("libsql://", "https://", 1).rstrip("/") + "/v2/pipeline"

    @staticmethod
    def _arg(v):
        if v is None:
            return {"type": "null"}
        if isinstance(v, bool):
            v = int(v)
        if isinstance(v, int):
            return {"type": "integer", "value": str(v)}
        if isinstance(v, float):
            return {"type": "float", "value": v}
        if isinstance(v, (bytes, bytearray)):
            return {"type": "blob", "base64": base64.b64encode(bytes(v)).decode()}
        return {"type": "text", "value": str(v)}

    @staticmethod
    def _val(c):
        t = c.get("type")
        if t == "null":
            return None
        if t == "integer":
            return int(c["value"])
        if t == "float":
            return float(c["value"])
        if t == "blob":
            b = c["base64"]
            return base64.b64decode(b + "=" * (-len(b) % 4))
        return c["value"]

    def batch(self, stmts):
        """Run several (sql, params) statements in one round trip and return a Cursor for each."""
        reqs = [{"type": "execute", "stmt": {"sql": s, "args": [self._arg(a) for a in (p or ())]}} for s, p in stmts]
        reqs.append({"type": "close"})
        r = self._http.post(self.url, json={"requests": reqs}, headers={"Authorization": "Bearer " + TURSO_AUTH}, timeout=20)
        if r.status_code != 200:
            raise sqlite3.OperationalError(f"Turso HTTP {r.status_code}: {r.text[:200]}")
        out = []
        for res in r.json()["results"][:len(stmts)]:
            if res["type"] != "ok":
                raise sqlite3.OperationalError(res["error"]["message"])
            x = res["response"]["result"]
            cols = [c["name"] for c in x["cols"]]
            rows = [Row(cols, [self._val(c) for c in row]) for row in x["rows"]]
            lid = x.get("last_insert_rowid")
            out.append(Cursor(rows, int(lid) if lid else None))
        return out

    def execute(self, sql, params=()):
        return self.batch([(sql, params)])[0]

    def executescript(self, script):
        self.batch([(s, ()) for s in script.split(";") if s.strip()])

    def commit(self):
        pass

    def close(self):
        pass


def connect():
    if USE_TURSO:
        return Turso()
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def multi(d, sqls):
    """Fetch the rows of several queries, in a single round trip on Turso."""
    if isinstance(d, Turso):
        return [c.fetchall() for c in d.batch([(s, ()) for s in sqls])]
    return [d.execute(s).fetchall() for s in sqls]


_known = set()  # members already saved this process, to skip a database write per request


def verify(init):
    """Check Telegram's signature on the Mini App login data and return the user's name."""
    try:
        pairs = dict(parse_qsl(init, keep_blank_values=True))
        h = pairs.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(key, check.encode(), hashlib.sha256).hexdigest(), h):
            return ""
        if time.time() - int(pairs["auth_date"]) > 7 * 86400:
            return ""
        u = json.loads(pairs["user"])
        return ((u.get("first_name", "") + " " + u.get("last_name", "")).strip() or u.get("username", ""))[:40]
    except Exception:
        return ""


def who():
    """Verified Telegram name when a bot token is set; otherwise the dev dropdown name."""
    if TOKEN:
        name = verify(request.headers.get("X-Init-Data", ""))
        if name and name not in _known:
            db().execute("insert or ignore into members values(?)", (name,))
            db().commit()
            _known.add(name)
        return name
    return (request.headers.get("X-Me") or "").strip()


def img(j):
    s = j.get("image") or ""
    if not s.startswith("data:image/jpeg;base64,"):
        return None
    try:
        b = base64.b64decode(s.split(",", 1)[1], validate=True)
    except Exception:
        return None
    return b if len(b) <= 500_000 else None


def init():
    c = connect()
    c.executescript("""
    create table if not exists members(name text primary key);
    create table if not exists entries(id integer primary key autoincrement, title text, maker text,
      kind text, link text, descr text, status text default 'queued', night text, cycle integer);
    create table if not exists votes(entry_id integer, voter text, fun integer, clever integer,
      finished integer, comment text, primary key(entry_id, voter));
    create table if not exists meta(k text primary key, v text);
    create table if not exists ideas(id integer primary key autoincrement, title text, maker text,
      descr text, status text default 'open');
    create table if not exists idea_votes(idea_id integer, voter text, primary key(idea_id, voter));""")
    for t in ("entries", "ideas"):
        try:
            c.execute(f"alter table {t} add column image blob")
        except sqlite3.OperationalError:
            pass
    c.commit()
    c.close()


init()


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close(_):
    d = g.pop("db", None)
    if d:
        d.close()


def cycle():
    r = db().execute("select v from meta where k='cycle'").fetchone()
    return int(r[0]) if r else 1


def err(msg, code=400):
    return jsonify(error=msg), code


@app.get("/api/state")
def state():
    if TOKEN and not who():
        return err("Open this app from Telegram.", 401)
    d = db()
    ents, votes, mem, ideas, iv, cy = multi(d, [
        "select id,title,maker,kind,link,descr,status,night,cycle,image is not null as has_img from entries order by id",
        "select * from votes",
        "select name from members order by name",
        "select id,title,maker,descr,status,image is not null as has_img from ideas order by id",
        "select * from idea_votes",
        "select v from meta where k='cycle'"])
    ents, votes, ideas, iv = ([dict(r) for r in x] for x in (ents, votes, ideas, iv))
    for e in ents:
        vs = [v for v in votes if v["entry_id"] == e["id"]]
        e["votes"] = vs
        e["score"] = round(sum(v["fun"] + v["clever"] + v["finished"] for v in vs) / (3 * len(vs)), 2) if vs else None
    members = [r[0] for r in mem]
    for i in ideas:
        i["votes"] = [v["voter"] for v in iv if v["idea_id"] == i["id"]]
    return jsonify(members=members, entries=ents, cycle=int(cy[0][0]) if cy else 1, ideas=ideas, me=who(), dev=not TOKEN)


@app.post("/api/member")
def add_member():
    if TOKEN:
        return err("Members join through Telegram.")
    name = (request.json.get("name") or "").strip()[:40]
    if not name:
        return err("Enter a name.")
    db().execute("insert or ignore into members values(?)", (name,))
    db().commit()
    return jsonify(ok=True)


@app.post("/api/entry")
def add_entry():
    j = request.json
    maker, title = who(), (j.get("title") or "").strip()[:80]
    if not maker or not is_member(maker):
        return err("Open this from Telegram, or pick who you are first.")
    if not title:
        return err("Give your entry a title.")
    link = (j.get("link") or "").strip()
    link = link if link.startswith(("http://", "https://")) else ""
    kind = j.get("kind") if j.get("kind") in ("game", "idea", "tool", "other") else "game"
    db().execute("insert into entries(title,maker,kind,link,descr,image) values(?,?,?,?,?,?)",
                 (title, maker, kind, link, (j.get("descr") or "")[:500], img(j)))
    db().commit()
    return jsonify(ok=True)


@app.post("/api/draw")
def draw():
    d = db()
    cyc = cycle()

    def pool(c):
        done = {r[0] for r in d.execute("select maker from entries where status='presented' and cycle=?", (c,))}
        return [r for r in d.execute("select * from entries where status='queued'") if r["maker"] not in done]

    p = pool(cyc)
    if not p:  # everyone with an entry has had a turn: start a new cycle
        cyc += 1
        d.execute("insert or replace into meta values('cycle',?)", (str(cyc),))
        p = pool(cyc)
    if not p:
        return err("No queued entries yet. Add one first.")
    maker = random.choice(sorted({r["maker"] for r in p}))
    e = random.choice([r for r in p if r["maker"] == maker])
    now = datetime.datetime.now().isoformat(timespec="seconds")
    d.execute("update entries set status='presented', night=?, cycle=? where id=?", (now, cyc, e["id"]))
    d.commit()
    return jsonify(id=e["id"])


@app.post("/api/entry/edit")
def edit_entry():
    j = request.json
    d = db()
    me = who()
    e = d.execute("select * from entries where id=?", (j.get("entry_id"),)).fetchone()
    if not e or not me or e["maker"] != me:
        return err("You can only edit your own entry.")
    link = (j.get("link") or "").strip()
    link = link if link.startswith(("http://", "https://")) else ""
    d.execute("update entries set title=?, link=?, descr=?, image=coalesce(?, image) where id=?",
              ((j.get("title") or "").strip()[:80] or e["title"], link, (j.get("descr") or "")[:500], img(j), e["id"]))
    d.commit()
    return jsonify(ok=True)


@app.post("/api/vote")
def vote():
    j = request.json
    d = db()
    e = d.execute("select * from entries where id=? and status='presented'", (j.get("entry_id"),)).fetchone()
    voter = who()
    if not e or not d.execute("select 1 from members where name=?", (voter,)).fetchone():
        return err("Pick who you are first.")
    if voter == e["maker"]:
        return err("You can't vote on your own entry.")
    try:
        s = [min(5, max(1, int(j.get(k)))) for k in ("fun", "clever", "finished")]
    except (TypeError, ValueError):
        return err("Scores must be 1 to 5.")
    d.execute("insert or replace into votes values(?,?,?,?,?,?)",
              (e["id"], voter, *s, (j.get("comment") or "")[:300]))
    d.commit()
    return jsonify(ok=True)


def is_member(name):
    return bool(db().execute("select 1 from members where name=?", (name,)).fetchone())


@app.post("/api/idea")
def add_idea():
    j = request.json
    maker, title = who(), (j.get("title") or "").strip()[:80]
    if not maker or not is_member(maker):
        return err("Open this from Telegram, or pick who you are first.")
    if not title:
        return err("Give your idea a title.")
    if dup_idea(title):
        return err("That idea has already been pitched. Vote for it instead.")
    db().execute("insert into ideas(title,maker,descr,image) values(?,?,?,?)", (title, maker, (j.get("descr") or "")[:500], img(j)))
    db().commit()
    return jsonify(ok=True)


def dup_idea(title, skip=None):
    """True if another idea has the same title, ignoring case, spacing and punctuation."""
    key = "".join(c for c in title.lower() if c.isalnum())
    return any("".join(c for c in r["title"].lower() if c.isalnum()) == key
               for r in db().execute("select id,title from ideas") if r["id"] != skip)


def own_open_idea(j):
    me = who()
    i = db().execute("select * from ideas where id=?", (j.get("idea_id"),)).fetchone()
    if not i or not me or i["maker"] != me:
        return None, err("You can only change your own idea.")
    if i["status"] != "open":
        return None, err("This idea was already chosen, so it can't be changed.")
    return i, None


@app.post("/api/idea/edit")
def edit_idea():
    j = request.json
    i, e = own_open_idea(j)
    if e:
        return e
    title = (j.get("title") or "").strip()[:80]
    if not title:
        return err("Give your idea a title.")
    if dup_idea(title, skip=i["id"]):
        return err("Another idea already has that title.")
    db().execute("update ideas set title=?, descr=?, image=coalesce(?, image) where id=?",
                 (title, (j.get("descr") or "")[:500], img(j), i["id"]))
    db().commit()
    return jsonify(ok=True)


@app.post("/api/idea/delete")
def delete_idea():
    i, e = own_open_idea(request.json)
    if e:
        return e
    d = db()
    d.execute("delete from idea_votes where idea_id=?", (i["id"],))
    d.execute("delete from ideas where id=?", (i["id"],))
    d.commit()
    return jsonify(ok=True)


@app.post("/api/idea/vote")
def vote_idea():
    j = request.json
    d = db()
    voter = who()
    i = d.execute("select * from ideas where id=? and status='open'", (j.get("idea_id"),)).fetchone()
    if not i or not is_member(voter):
        return err("Pick who you are first.")
    if voter == i["maker"]:
        return err("You can't vote for your own idea.")
    if d.execute("select 1 from idea_votes where idea_id=? and voter=?", (i["id"], voter)).fetchone():
        d.execute("delete from idea_votes where idea_id=? and voter=?", (i["id"], voter))
    else:
        d.execute("insert into idea_votes values(?,?)", (i["id"], voter))
    d.commit()
    return jsonify(ok=True)


@app.post("/api/idea/pick")
def pick_idea():
    d = db()
    top = d.execute("""select i.id from ideas i left join idea_votes v on v.idea_id=i.id
      where i.status='open' group by i.id order by count(v.voter) desc, i.id limit 1""").fetchone()
    if not top:
        return err("No open ideas to pick from.")
    d.execute("update ideas set status='chosen' where id=?", (top["id"],))
    d.commit()
    return jsonify(id=top["id"])


@app.get("/img/<kind>/<int:i>")
def image(kind, i):
    if kind not in ("entries", "ideas"):
        return err("Not found", 404)
    r = db().execute(f"select image from {kind} where id=?", (i,)).fetchone()
    if not r or not r[0]:
        return err("Not found", 404)
    return Response(r[0], mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/")
def home():
    return PAGE


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Programmers Arcade</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:#f2f4f7;--card:#fff;--ink:#16202b;--mute:#5d6b7a;--line:#d8dee6;--acc:#2a56e8;--hi:#c77a00}
@media (prefers-color-scheme:dark){:root{--bg:#10171f;--card:#18222d;--ink:#e8edf2;--mute:#93a1b0;--line:#2b3a49;--acc:#7b9bff;--hi:#f0b44a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 "Segoe UI",system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:16px}
h1{margin:8px 0 2px;font-size:1.7rem;letter-spacing:-.02em}
h2{font-size:1.15rem;margin:20px 0 8px}h3{margin:0;font-size:1.05rem}
.m{color:var(--mute);font-size:.9rem;margin:2px 0 6px}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:10px 0}
nav{display:flex;gap:4px;border-bottom:1px solid var(--line);margin:10px 0 14px;overflow-x:auto}
nav button{background:none;border:0;border-bottom:3px solid transparent;color:var(--mute);padding:10px 12px;font:inherit;cursor:pointer}
nav button.on{color:var(--ink);border-color:var(--acc);font-weight:600}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin:0 0 12px}
input,select,textarea{font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:7px 9px;max-width:100%}
textarea{width:100%}
button.go{background:var(--acc);color:#fff;border:0;border-radius:6px;padding:8px 14px;font:inherit;font-weight:600;cursor:pointer}
button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible,summary:focus-visible{outline:3px solid var(--hi);outline-offset:2px}
.draw{width:100%;padding:18px;font-size:1.2rem}
img{max-width:100%;max-height:320px;border-radius:8px;margin:6px 0;display:block}
blockquote{margin:6px 0;padding:2px 10px;border-left:3px solid var(--line);color:var(--mute)}
small{color:var(--mute);font-weight:400}
.sc{color:var(--hi);font-weight:700}
label{margin-right:8px;display:inline-block}
summary{cursor:pointer;color:var(--acc);margin-top:6px}
ol{padding-left:22px}li{margin:4px 0}
</style></head><body><main>
<h1>Programmers Arcade</h1>
<p class="m">Game Jam Nights: one maker a night, everyone plays, everyone votes.</p>
<div class="bar">
  <select id="me" aria-label="Who are you?" onchange="setMe(this.value)"></select>
  <input id="nn" placeholder="New here? Type your name" maxlength="40">
  <button class="go" onclick="join()">Join</button>
</div>
<nav>
  <button data-t="night" onclick="go('night')">Nights</button>
  <button data-t="entries" onclick="go('entries')">Entries</button>
  <button data-t="ideas" onclick="go('ideas')">Ideas</button>
  <button data-t="board" onclick="go('board')">Leaderboard</button>
  <button data-t="rules" onclick="go('rules')">Rules</button>
</nav>
<div id="view"></div>
</main>
<script>
let S={members:[],entries:[],cycle:1},me=localStorage.getItem('me')||'',tab='night';
const $=s=>document.querySelector(s);
const TG=window.Telegram&&Telegram.WebApp;if(TG){TG.ready();TG.expand()}
const IMG=(k,e)=>e.has_img?'<img src="/img/'+k+'/'+e.id+'" alt="" loading="lazy">':'';
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(p,b){
  const h={'Content-Type':'application/json','X-Init-Data':TG?TG.initData:'','X-Me':me};
  const r=await fetch(p,b?{method:'POST',headers:h,body:JSON.stringify(b)}:{headers:h});
  const j=await r.json();
  if(!r.ok){alert(j.error||'Something went wrong');throw new Error(j.error)}
  return j}
async function load(){S=await api('/api/state');if(S.me)me=S.me;render()}
function pic(id){return new Promise(res=>{const f=$('#'+id).files[0];if(!f)return res('');const im=new Image();im.onload=()=>{const k=Math.min(1,800/Math.max(im.width,im.height)),c=document.createElement('canvas');c.width=im.width*k;c.height=im.height*k;c.getContext('2d').drawImage(im,0,0,c.width,c.height);res(c.toDataURL('image/jpeg',.8))};im.onerror=()=>res('');im.src=URL.createObjectURL(f)})}
function go(t){tab=t;render()}
function setMe(v){me=v;localStorage.setItem('me',v);render()}
async function join(){const n=$('#nn').value.trim();if(!n)return;await api('/api/member',{name:n});me=n;localStorage.setItem('me',n);$('#nn').value='';load()}
async function draw(){const r=await api('/api/draw',{});await load();const e=S.entries.find(x=>x.id==r.id);
  $('#tonight').innerHTML='<div class="card"><h2>Tonight: '+esc(e.maker)+'</h2><p>'+esc(e.title)+'</p></div>'}
async function addEntry(){
  await api('/api/entry',{maker:me,title:$('#t').value,kind:$('#k').value,link:$('#l').value,descr:$('#d').value,image:await pic('p')});
  tab='entries';load()}
async function vote(id){
  await api('/api/vote',{entry_id:id,voter:me,fun:$('#f'+id).value,clever:$('#c'+id).value,finished:$('#n'+id).value,comment:$('#m'+id).value});
  load()}
async function addIdea(){await api('/api/idea',{maker:me,title:$('#it').value,descr:$('#ii').value,image:await pic('pi')});load()}
async function voteIdea(id){await api('/api/idea/vote',{idea_id:id,voter:me});load()}
async function editIdea(id){await api('/api/idea/edit',{idea_id:id,title:$('#gt'+id).value,descr:$('#gd'+id).value,image:await pic('gp'+id)});load()}
async function delIdea(id){if(confirm('Delete this idea and its votes?')){await api('/api/idea/delete',{idea_id:id});load()}}
function ideaForm(i){return '<details><summary>Edit or delete my idea</summary><p><input id="gt'+i.id+'" value="'+esc(i.title)+'" maxlength="80" style="width:100%"></p><textarea id="gd'+i.id+'" rows="3">'+esc(i.descr)+'</textarea><p><input id="gp'+i.id+'" type="file" accept="image/*"></p><p><button class="go" onclick="editIdea('+i.id+')">Save changes</button> <button onclick="delIdea('+i.id+')">Delete</button></p></details>'}
async function pickIdea(){if(confirm('Pick the top-ranked idea as the one we build?')){await api('/api/idea/pick',{});load()}}
async function editEntry(id){await api('/api/entry/edit',{entry_id:id,title:$('#et'+id).value,link:$('#el'+id).value,descr:$('#ed'+id).value,image:await pic('ep'+id)});load()}
function editForm(e){return '<details><summary>Edit your entry</summary><p><input id="et'+e.id+'" value="'+esc(e.title)+'" maxlength="80" style="width:100%"></p><p><input id="el'+e.id+'" value="'+esc(e.link)+'" placeholder="Link (optional)" style="width:100%"></p><textarea id="ed'+e.id+'" rows="3">'+esc(e.descr)+'</textarea><p><input id="ep'+e.id+'" type="file" accept="image/*"></p><p><button class="go" onclick="editEntry('+e.id+')">Save changes</button></p></details>'}
function voteForm(e){
  const s=(k,l)=>'<label>'+l+' <select id="'+k+e.id+'">'+[5,4,3,2,1].map(i=>'<option>'+i+'</option>').join('')+'</select></label>';
  return '<details><summary>Vote or update your vote</summary><p>'+s('f','Fun')+s('c','Clever')+s('n','Finished')+
   '</p><textarea id="m'+e.id+'" rows="2" placeholder="Say something kind and useful (optional)"></textarea>'+
   '<p><button class="go" onclick="vote('+e.id+')">Save vote</button></p></details>'}
function card(e){
  return '<div class="card"><h3>'+esc(e.title)+' <small>'+esc(e.kind)+'</small></h3><p class="m">by '+esc(e.maker)+', '+e.night.slice(0,10)+
   ', cycle '+e.cycle+(e.score!=null?', <span class="sc">'+e.score+'/5</span> from '+e.votes.length+' votes':', no votes yet')+'</p>'+
   IMG('entries',e)+
   (e.link?'<p><a href="'+esc(e.link)+'" target="_blank" rel="noopener">Open it</a></p>':'')+
   (e.descr?'<p>'+esc(e.descr)+'</p>':'')+
   e.votes.filter(v=>v.comment).map(v=>'<blockquote>'+esc(v.comment)+' <i>'+esc(v.voter)+'</i></blockquote>').join('')+voteForm(e)+(e.maker==me?editForm(e):'')+'</div>'}
const V={
ideas(){
  const open=S.ideas.filter(i=>i.status=='open').sort((a,b)=>b.votes.length-a.votes.length||a.id-b.id),
   won=S.ideas.filter(i=>i.status=='chosen');
  return '<div class="card"><h3>Pitch something to build</h3><p class="m">An app, a site, a robot, a tool, anything. Pitch from Tuesday, vote through Friday.</p>'+
   '<p><input id="it" placeholder="Idea title" maxlength="80" style="width:100%"></p><textarea id="ii" rows="3" placeholder="What would we build, and why?"></textarea><p class="m">Picture or sketch (optional)</p><input id="pi" type="file" accept="image/*">'+
   '<p><button class="go" onclick="addIdea()">Post idea</button></p></div><h2>Ranking</h2>'+
   (open.map((i,n)=>'<div class="card"><h3>#'+(n+1)+' '+esc(i.title)+' <span class="sc">'+i.votes.length+' votes</span></h3><p class="m">by '+esc(i.maker)+'</p>'+IMG('ideas',i)+'<p>'+esc(i.descr)+'</p>'+
    '<button class="go" onclick="voteIdea('+i.id+')">'+(i.votes.includes(me)?'Remove my vote':'Vote for this')+'</button>'+(i.maker==me?ideaForm(i):'')+'</div>').join('')||'<p class="m">No ideas yet. Be the first to pitch.</p>')+
   (open.length?'<p><button class="go" onclick="pickIdea()">Pick the top idea</button></p>':'')+
   '<h2>Chosen to build</h2>'+(won.map(i=>'<div class="card"><h3>'+esc(i.title)+' <span class="sc">'+i.votes.length+' votes</span></h3><p class="m">by '+esc(i.maker)+'</p>'+IMG('ideas',i)+'<p>'+esc(i.descr)+'</p></div>').join('')||'<p class="m">Nothing chosen yet.</p>')},
night(){
  const done=S.entries.filter(e=>e.status=='presented').sort((a,b)=>b.night.localeCompare(a.night));
  return '<div id="tonight"></div><button class="go draw" onclick="draw()">Draw tonight\'s maker</button>'+
   '<p class="m">Everyone with an entry gets one turn per cycle before anyone goes twice. Now in cycle '+S.cycle+'.</p><h2>Past nights</h2>'+
   (done.map(card).join('')||'<p class="m">No nights yet. Add entries, then draw.</p>')},
entries(){
  const q=S.entries.filter(e=>e.status=='queued');
  return '<div class="card"><h3>Add an entry</h3><p class="m">A game for Game Jam Nights. You can add more than one. Build ideas go in the Ideas tab.</p>'+
   '<p><input id="t" placeholder="Title" maxlength="80"> <select id="k"><option>game</option><option>tool</option><option>other</option></select></p>'+
   '<p><input id="l" placeholder="Link (optional)" style="width:100%"></p><textarea id="d" rows="3" placeholder="What is it? How do you play?"></textarea><p class="m">Picture (optional)</p><input id="p" type="file" accept="image/*">'+
   '<p><button class="go" onclick="addEntry()">Add entry</button></p></div><h2>Waiting for a draw</h2>'+
   (q.map(e=>'<div class="card"><h3>'+esc(e.title)+' <small>'+esc(e.kind)+'</small></h3><p class="m">by '+esc(e.maker)+'</p>'+IMG('entries',e)+'<p>'+esc(e.descr)+'</p></div>').join('')||'<p class="m">Nothing queued.</p>')},
board(){
  const sc=S.entries.filter(e=>e.score!=null).sort((a,b)=>b.score-a.score),mk={};
  sc.forEach(e=>(mk[e.maker]=mk[e.maker]||[]).push(e.score));
  const mr=Object.entries(mk).map(([k,v])=>[k,v.reduce((a,b)=>a+b)/v.length]).sort((a,b)=>b[1]-a[1]);
  return '<h2>Entries</h2><ol>'+(sc.map(e=>'<li>'+esc(e.title)+' by '+esc(e.maker)+' <span class="sc">'+e.score+'</span></li>').join('')||'<p class="m">No votes yet.</p>')+
   '</ol><h2>Makers</h2><p class="m">Average across their entries.</p><ol>'+mr.map(([k,v])=>'<li>'+esc(k)+' <span class="sc">'+v.toFixed(2)+'</span></li>').join('')+'</ol>'},
rules(){
  const R=['No one is a boss. Ask anything, any time.',
   'A game must be made for programmers and make coding fun: bug hunts, code puzzles, output guessing, terminal adventures, anything.',
   'Playable in 5 to 10 minutes, on a phone or a laptop. Share a link or clear run steps.',
   'Finished enough to start and end: it needs a win, a lose or a score.',
   'Give it a leaderboard or a scoring system, even a simple one.',
   'Any stack is fine. AI is allowed, but you must be able to explain how your game works.',
   'Original work. Credit anything you borrowed.',
   'You can have more than one entry. Each one waits for its own draw.',
   'Build ideas can be anything: an app, a tool, a robot, art. Pitch them on the Ideas tab. Everyone votes, and the top idea gets built for the Programmers Arcade, our long-term shared project.',
   'Every game is judged the night it is presented. Everyone votes except on their own: score Fun, Clever and Finished from 1 to 5.',
   'Comments are kind and useful. Say what worked and what you would try next.',
   'Unfinished work is welcome. Show it anyway.'];
  return '<h2>Game rules</h2><ol>'+R.map(r=>'<li>'+esc(r)+'</li>').join('')+'</ol>'+
   '<h2>Weekly rhythm</h2><p>Tuesday: pitch build ideas. Every evening: one maker presents and the game is judged that night. Friday: idea voting closes and we pick the top one.</p>'}
};
function render(){
  document.querySelector('.bar').style.display=S.dev?'flex':'none';
  $('#me').innerHTML='<option value="">Who are you?</option>'+S.members.map(m=>'<option'+(m==me?' selected':'')+'>'+esc(m)+'</option>').join('');
  document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('on',b.dataset.t==tab));
  const open=[...document.querySelectorAll('details[open]')].length;
  $('#view').innerHTML=V[tab]()}
load();
</script></body></html>"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
