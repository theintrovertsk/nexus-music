from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect, Depends, Request
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect, Depends
from fastapi.responses import StreamingResponse, JSONResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import JWTError, jwt
from passlib.context import CryptContext
from pydantic import BaseModel
import yt_dlp, httpx, asyncio, re, random, string, json, os, base64, tempfile
from datetime import datetime, timedelta
from collections import defaultdict

app = FastAPI(title="Nexus Music API", version="5.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])

SECRET_KEY = "nexus-music-secret-2024-xk92"
ALGORITHM  = "HS256"
pwd_ctx    = CryptContext(schemes=["bcrypt"], deprecated="auto")
bearer     = HTTPBearer(auto_error=False)

users: dict = {}
rooms: dict = {}
room_sockets: dict = defaultdict(list)
_cookies_file = None

def get_cookies_file():
    global _cookies_file
    if _cookies_file and os.path.exists(_cookies_file):
        return _cookies_file
    cookies_b64 = os.environ.get("YOUTUBE_COOKIES", "")
    if cookies_b64:
        try:
            tmp = tempfile.NamedTemporaryFile(mode="wb", suffix=".txt", delete=False)
            tmp.write(base64.b64decode(cookies_b64))
            tmp.close()
            _cookies_file = tmp.name
            return _cookies_file
        except: pass
    return None

def ydl_opts(extra={}):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
    }
    cf = get_cookies_file()
    if cf: opts["cookiefile"] = cf
    opts.update(extra)
    return opts

def sanitize(t): return re.sub(r"[^\w\s\-\.]", "", t).strip()
def thumb(vid): return f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"

def hash_pw(pw): return pwd_ctx.hash(pw)
def verify_pw(pw, h): return pwd_ctx.verify(pw, h)
def create_token(username):
    exp = datetime.utcnow() + timedelta(hours=72)
    return jwt.encode({"sub": username, "exp": exp}, SECRET_KEY, algorithm=ALGORITHM)
def decode_token(token):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload.get("sub")
    except: return None
def current_user(creds: HTTPAuthorizationCredentials = Depends(bearer)):
    if not creds: raise HTTPException(401, "not authenticated")
    username = decode_token(creds.credentials)
    if not username or username not in users: raise HTTPException(401, "invalid token")
    return username

def gen_code():
    while True:
        code = "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
        if code not in rooms: return code

class AuthBody(BaseModel):
    username: str
    password: str

@app.post("/auth/register")
async def register(body: AuthBody):
    u = body.username.strip().lower()
    if len(u) < 3: raise HTTPException(400, "username too short")
    if len(body.password) < 4: raise HTTPException(400, "password too short")
    if u in users: raise HTTPException(409, "username taken")
    users[u] = {"password_hash": hash_pw(body.password)}
    return {"token": create_token(u), "username": u}

@app.post("/auth/login")
async def login(body: AuthBody):
    u = body.username.strip().lower()
    if u not in users or not verify_pw(body.password, users[u]["password_hash"]):
        raise HTTPException(401, "invalid credentials")
    return {"token": create_token(u), "username": u}

@app.get("/auth/me")
async def me(username: str = Depends(current_user)):
    return {"username": username}

@app.get("/search")
async def search(q: str = Query(..., min_length=1), limit: int = 20):
    query = sanitize(q)
    if not query: raise HTTPException(400, "empty query")
    def _s():
        with yt_dlp.YoutubeDL(ydl_opts({"extract_flat": True})) as ydl:
            r = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            return [{"id": e.get("id"), "title": e.get("title"),
                     "artist": e.get("uploader") or e.get("channel") or "Unknown",
                     "duration": e.get("duration"),
                     "thumbnail": thumb(e.get("id"))}
                    for e in r.get("entries", []) if e and e.get("id")]
    loop = asyncio.get_event_loop()
    results = await loop.run_in_executor(None, _s)
    return JSONResponse({"results": results, "query": query})

@app.get("/trending")
async def trending():
    def _t():
        with yt_dlp.YoutubeDL(ydl_opts({"extract_flat": True})) as ydl:
            r = ydl.extract_info("ytsearch20:top hindi songs 2024", download=False)
            return [{"id": e.get("id"), "title": e.get("title"),
                     "artist": e.get("uploader") or "Unknown",
                     "duration": e.get("duration"),
                     "thumbnail": thumb(e.get("id"))}
                    for e in r.get("entries", []) if e and e.get("id")]
    loop = asyncio.get_event_loop()
    results = await loop.run_in_executor(None, _t)
    return JSONResponse({"results": results})

@app.get("/related/{video_id}")
async def related(video_id: str):
    def _r():
        with yt_dlp.YoutubeDL(ydl_opts({"extract_flat": True})) as ydl:
            r = ydl.extract_info(f"ytsearch10:recommended songs", download=False)
            entries = [e for e in r.get("entries", []) if e and e.get("id") and e.get("id") != video_id]
            random.shuffle(entries)
            return [{"id": e.get("id"), "title": e.get("title"),
                     "artist": e.get("uploader") or "Unknown",
                     "duration": e.get("duration"),
                     "thumbnail": thumb(e.get("id"))}
                    for e in entries[:8]]
    loop = asyncio.get_event_loop()
    try:
        results = await loop.run_in_executor(None, _r)
        return JSONResponse({"results": results})
    except:
        return JSONResponse({"results": []})

@app.get("/stream/{video_id}")
async def stream(video_id: str, request: Request):
    # Prefer browser-friendly formats first
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio[acodec=aac]/bestaudio/best",
        "noplaylist": True,
    }

    def _extract():
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
            formats = info.get("formats") or []
            # audio-only with real url
            audio = [f for f in formats if f.get("acodec") != "none" and f.get("url") and not f.get("vcodec") or f.get("vcodec") == "none"]
            if not audio:
                audio = [f for f in formats if f.get("url") and f.get("acodec") != "none"]
            if not audio:
                raise Exception("no audio format found")
            # prefer m4a / aac / higher abr
            def score(f):
                ext = (f.get("ext") or "").lower()
                abr = f.get("abr") or 0
                if ext in ("m4a", "mp4"): return 1000 + abr
                if ext == "mp3": return 800 + abr
                if "aac" in (f.get("acodec") or ""): return 700 + abr
                return abr
            best = max(audio, key=score)
            return best["url"], best.get("ext") or "m4a", best.get("filesize") or best.get("filesize_approx")

    loop = asyncio.get_event_loop()
    try:
        stream_url, ext, filesize = await loop.run_in_executor(None, _extract)
    except Exception as e:
        raise HTTPException(404, f"stream extract failed: {e}")

    # map content-type
    if ext in ("m4a", "mp4"):
        media_type = "audio/mp4"
    elif ext == "mp3":
        media_type = "audio/mpeg"
    elif ext == "webm":
        media_type = "audio/webm"
    else:
        media_type = "audio/mpeg"

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.youtube.com/",
    }

    range_header = request.headers.get("range")

    async def gen():
        async with httpx.AsyncClient(timeout=60, follow_redirects=True, headers=headers) as client:
            req_headers = dict(headers)
            if range_header:
                req_headers["Range"] = range_header
            async with client.stream("GET", stream_url, headers=req_headers) as r:
                async for chunk in r.aiter_bytes(65536):
                    yield chunk

    response_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
    }

    status_code = 206 if range_header else 200

    # if upstream supports range we still just stream; browser gets what it needs
    return StreamingResponse(
        gen(),
        status_code=status_code,
        media_type=media_type,
        headers=response_headers,
    )

@app.get("/health")
async def health(): return {"status": "alive", "version": "5.0.0"}

@app.post("/rooms/create")
async def create_room(username: str = Depends(current_user)):
    code = gen_code()
    rooms[code] = {"code":code,"host":username,"members":[username],
                   "current_track":None,"is_playing":False,"progress":0,
                   "queue":[],"messages":[],"created_at":datetime.utcnow().isoformat()}
    return rooms[code]

@app.get("/rooms/{code}")
async def get_room(code: str, username: str = Depends(current_user)):
    code = code.upper()
    if code not in rooms: raise HTTPException(404, "room not found")
    return rooms[code]

@app.post("/rooms/{code}/join")
async def join_room(code: str, username: str = Depends(current_user)):
    code = code.upper()
    if code not in rooms: raise HTTPException(404, "room not found")
    room = rooms[code]
    if username not in room["members"]: room["members"].append(username)
    await broadcast(code, {"type":"member_join","username":username,"members":room["members"]})
    return room

@app.post("/rooms/{code}/leave")
async def leave_room(code: str, username: str = Depends(current_user)):
    code = code.upper()
    if code not in rooms: return {"ok":True}
    room = rooms[code]
    if username in room["members"]: room["members"].remove(username)
    if not room["members"]: del rooms[code]
    else:
        if room["host"] == username: room["host"] = room["members"][0]
        await broadcast(code, {"type":"member_leave","username":username,"members":room["members"]})
    return {"ok":True}

async def broadcast(code, msg, exclude=None):
    dead = []
    for ws in room_sockets[code]:
        if ws == exclude: continue
        try: await ws.send_text(json.dumps(msg))
        except: dead.append(ws)
    for d in dead:
        if d in room_sockets[code]: room_sockets[code].remove(d)

@app.websocket("/ws/room/{code}")
async def room_ws(websocket: WebSocket, code: str):
    code = code.upper()
    await websocket.accept()
    try:
        auth_msg = await asyncio.wait_for(websocket.receive_text(), timeout=10)
        data = json.loads(auth_msg)
        token = data.get("token","")
    except:
        await websocket.close(1008); return
    username = decode_token(token)
    if not username:
        await websocket.send_text(json.dumps({"type":"error","msg":"invalid token"}))
        await websocket.close(1008); return
    if code not in rooms:
        await websocket.send_text(json.dumps({"type":"error","msg":"room not found"}))
        await websocket.close(1008); return
    room = rooms[code]
    if username not in room["members"]: room["members"].append(username)
    room_sockets[code].append(websocket)
    await websocket.send_text(json.dumps({"type":"room_state","room":room,"username":username}))
    await broadcast(code, {"type":"member_join","username":username,"members":room["members"]}, exclude=websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            mtype = msg.get("type")
            if mtype == "chat":
                chat_msg = {"type":"chat","username":username,
                            "text":msg.get("text","")[:300],
                            "timestamp":datetime.utcnow().isoformat()}
                room["messages"].append(chat_msg)
                if len(room["messages"]) > 100: room["messages"] = room["messages"][-100:]
                await broadcast(code, chat_msg)
            elif mtype == "play_track" and room["host"] == username:
                room["current_track"] = msg.get("track")
                room["is_playing"] = True; room["progress"] = 0
                await broadcast(code, {"type":"play_track","track":room["current_track"],"progress":0})
            elif mtype == "toggle_play" and room["host"] == username:
                room["is_playing"] = not room["is_playing"]
                await broadcast(code, {"type":"playback","is_playing":room["is_playing"],
                                       "progress":msg.get("progress",room["progress"])})
            elif mtype == "seek" and room["host"] == username:
                room["progress"] = msg.get("progress",0)
                await broadcast(code, {"type":"seek","progress":room["progress"]})
            elif mtype == "ping":
                await websocket.send_text(json.dumps({"type":"pong"}))
    except WebSocketDisconnect: pass
    finally:
        if websocket in room_sockets[code]: room_sockets[code].remove(websocket)
        if username in room.get("members",[]): room["members"].remove(username)
        if not room.get("members") and code in rooms: del rooms[code]
        elif code in rooms:
            if room.get("host") == username and room.get("members"):
                room["host"] = room["members"][0]
            await broadcast(code, {"type":"member_leave","username":username,
                                   "members":room.get("members",[])})
          
