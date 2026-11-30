"""Study.ai - ringkas materi apa saja: ringkasan bab, mindmap, kuis 50 soal, timer fokus."""
import base64
import io
import json
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from authlib.integrations.flask_client import OAuth
from dotenv import load_dotenv
from flask import Flask, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
app = Flask(__name__)
app.secret_key = os.environ["SECRET_KEY"]
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

DB = os.getenv("DB_PATH", "studyai.db")
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
BATAS_HARIAN = int(os.getenv("BATAS_HARIAN", "15"))
MAKS_MB = int(os.getenv("MAKS_MB", "100"))
app.config["MAX_CONTENT_LENGTH"] = MAKS_MB * 1024 * 1024
API = "https://generativelanguage.googleapis.com"
KUNCI = {"x-goog-api-key": os.environ["GEMINI_API_KEY"]}

FORMAT_TEKS = {"txt", "md", "csv", "json", "html", "srt", "vtt"}
FORMAT_AI = {
    "pdf": "application/pdf",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
    "mp3": "audio/mp3", "wav": "audio/wav", "m4a": "audio/aac", "aac": "audio/aac",
    "ogg": "audio/ogg", "flac": "audio/flac",
    "mp4": "video/mp4", "mov": "video/mov", "mpeg": "video/mpeg", "mpg": "video/mpg",
    "avi": "video/avi", "webm": "video/webm", "wmv": "video/wmv", "3gp": "video/3gpp",
}

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def tutup(_):
    d = g.pop("db", None)
    if d:
        d.close()


with sqlite3.connect(DB) as c:
    c.executescript(
        """create table if not exists users(id integer primary key, email text unique, name text, pw text);
           create table if not exists hasil(user_id integer primary key, data text);
           create table if not exists pakai(user_id integer, hari text, n integer, primary key(user_id, hari));"""
    )


def user_now():
    uid = session.get("uid")
    return db().execute("select * from users where id=?", (uid,)).fetchone() if uid else None


def masuk(uid):
    session.clear()
    session["uid"] = uid


def balik(pesan):
    return redirect(url_for("index", e=pesan))

oauth = OAuth(app)
if os.getenv("GOOGLE_CLIENT_ID"):
    oauth.register(
        "google",
        client_id=os.environ["GOOGLE_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )
if os.getenv("FACEBOOK_CLIENT_ID"):
    oauth.register(
        "facebook",
        client_id=os.environ["FACEBOOK_CLIENT_ID"],
        client_secret=os.environ["FACEBOOK_CLIENT_SECRET"],
        api_base_url="https://graph.facebook.com/",
        access_token_url="https://graph.facebook.com/oauth/access_token",
        authorize_url="https://www.facebook.com/dialog/oauth",
        client_kwargs={"scope": "email"},
    )


@app.get("/")
def index():
    return render_template(
        "index.html",
        user=user_now(),
        error=request.args.get("e"),
        google=bool(os.getenv("GOOGLE_CLIENT_ID")),
        facebook=bool(os.getenv("FACEBOOK_CLIENT_ID")),
    )


@app.post("/daftar")
def daftar():
    email = request.form.get("email", "").strip().lower()
    pw = request.form.get("password", "")
    if "@" not in email or len(pw) < 8:
        return balik("Email tidak valid atau kata sandi kurang dari 8 karakter.")
    try:
        cur = db().execute(
            "insert into users(email,name,pw) values(?,?,?)",
            (email, email.split("@")[0], generate_password_hash(pw)),
        )
        db().commit()
    except sqlite3.IntegrityError:
        return balik("Email sudah terdaftar.")
    masuk(cur.lastrowid)
    return redirect("/")


@app.post("/masuk")
def masuk_email():
    email = request.form.get("email", "").strip().lower()
    u = db().execute("select * from users where email=?", (email,)).fetchone()
    if not u or not u["pw"] or not check_password_hash(u["pw"], request.form.get("password", "")):
        return balik("Email atau kata sandi salah.")
    masuk(u["id"])
    return redirect("/")


@app.get("/keluar")
def keluar():
    session.clear()
    return redirect("/")


@app.get("/auth/<provider>")
def auth_mulai(provider):
    if provider not in ("google", "facebook") or not hasattr(oauth, provider):
        return balik("Penyedia login belum dikonfigurasi.")
    return getattr(oauth, provider).authorize_redirect(url_for("auth_balik", provider=provider, _external=True))


@app.get("/auth/<provider>/callback")
def auth_balik(provider):
    try:
        klien = getattr(oauth, provider)
        token = klien.authorize_access_token()
        if provider == "google":
            info = token["userinfo"]
            email, nama = info["email"], info.get("name", "")
        else:
            info = klien.get("me?fields=id,name,email", token=token).json()
            email, nama = info.get("email") or f"fb{info['id']}@facebook.local", info.get("name", "")
    except Exception:
        return balik("Login gagal. Coba lagi.")
    email = email.lower()
    u = db().execute("select * from users where email=?", (email,)).fetchone()
    if not u:
        cur = db().execute("insert into users(email,name) values(?,?)", (email, nama or email.split("@")[0]))
        db().commit()
        uid = cur.lastrowid
    else:
        uid = u["id"]
    masuk(uid)
    return redirect("/")

# ---------------------------------------------------------------- AI (Gemini, kunci aman di server)
def gemini(prompt, bagian=None, json_mode=True):
    """Panggil Gemini. `bagian` = file/gambar/audio/video yang ikut dikirim."""
    cfg = {"temperature": 0.4}
    if json_mode:
        cfg["responseMimeType"] = "application/json"
    r = requests.post(
        f"{API}/v1beta/models/{MODEL}:generateContent",
        headers=KUNCI,
        json={"contents": [{"parts": [*(bagian or []), {"text": prompt}]}], "generationConfig": cfg},
        timeout=900,
    )
    if not r.ok:
        try:
            pesan = r.json().get("error", {}).get("message", "permintaan gagal")
        except ValueError:
            pesan = f"HTTP {r.status_code}"
        raise RuntimeError(pesan)
    teks = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
    return json.loads(teks) if json_mode else teks


def unggah(data, mime):
    """File besar (>15 MB) diunggah lewat Gemini Files API, lalu ditunggu sampai siap."""
    r = requests.post(
        f"{API}/upload/v1beta/files",
        headers={**KUNCI, "X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
                 "X-Goog-Upload-Header-Content-Length": str(len(data)),
                 "X-Goog-Upload-Header-Content-Type": mime, "Content-Type": "application/json"},
        json={"file": {"display_name": "materi"}}, timeout=60)
    r.raise_for_status()
    r2 = requests.post(
        r.headers["x-goog-upload-url"],
        headers={"Content-Length": str(len(data)), "X-Goog-Upload-Offset": "0",
                 "X-Goog-Upload-Command": "upload, finalize"},
        data=data, timeout=900)
    r2.raise_for_status()
    f = r2.json()["file"]
    for _ in range(100):  # video panjang butuh waktu diproses
        if f.get("state", "ACTIVE") != "PROCESSING":
            break
        time.sleep(3)
        f = requests.get(f"{API}/v1beta/{f['name']}", headers=KUNCI, timeout=30).json()
    if f.get("state", "ACTIVE") != "ACTIVE":
        raise RuntimeError("File gagal diproses oleh AI.")
    return f


PROMPT_EKSTRAK = (
    "Ekstrak seluruh isi materi ini menjadi teks Bahasa Indonesia yang lengkap dan terstruktur. "
    "Untuk audio/video: transkripsikan isi pembicaraan dan sertakan hal penting yang tampil di layar. "
    "Untuk dokumen/gambar: salin semua teks, tabel, rumus, dan jelaskan diagram. "
    "Jangan meringkas dan jangan menambah informasi dari luar."
)


def ekstrak(f, yt):
    """Ubah file unggahan atau tautan YouTube menjadi teks materi."""
    if yt:
        if not re.match(r"https?://(www\.|m\.)?(youtube\.com|youtu\.be)/", yt):
            raise ValueError("Tautan harus dari YouTube.")
        return gemini(PROMPT_EKSTRAK, [{"file_data": {"file_uri": yt}}], json_mode=False)

    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    data = f.read()
    if ext in FORMAT_TEKS:
        return data.decode("utf-8", "ignore")
    if ext == "docx":
        from docx import Document
        doc = Document(io.BytesIO(data))
        baris = [p.text for p in doc.paragraphs]
        for tb in doc.tables:
            baris += [" | ".join(c.text for c in row.cells) for row in tb.rows]
        return "\n".join(baris)
    if ext == "pptx":
        from pptx import Presentation
        baris = []
        for i, s in enumerate(Presentation(io.BytesIO(data)).slides, 1):
            baris.append(f"Slide {i}:")
            baris += [sh.text_frame.text for sh in s.shapes if sh.has_text_frame]
        return "\n".join(baris)
    if ext in FORMAT_AI:
        mime, nama = FORMAT_AI[ext], None
        try:
            if len(data) > 15 * 1024 * 1024:
                fl = unggah(data, mime)
                nama = fl["name"]
                bagian = [{"file_data": {"mime_type": mime, "file_uri": fl["uri"]}}]
            else:
                bagian = [{"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}]
            return gemini(PROMPT_EKSTRAK, bagian, json_mode=False)
        finally:
            if nama:
                requests.delete(f"{API}/v1beta/{nama}", headers=KUNCI, timeout=30)
    raise ValueError("Format file belum didukung (file .doc/.ppt lama: simpan dulu sebagai .docx/.pptx).")


@app.errorhandler(413)
def terlalu_besar(_):
    return jsonify(error=f"File terlalu besar (maksimal {MAKS_MB} MB)."), 413


def dasar(teks):
    if len(teks) < 200:
        return f'Topik: "{teks}". Gunakan pengetahuan Anda untuk menyusun materi lengkap.'
    return f'Materi:\n"""{teks}"""'


PROMPT_UTAMA = (
    '{d}\nTulis dalam Bahasa Indonesia. Balas JSON: {{"judul":str,"bab":[{{"judul":str,"ringkasan":str '
    '(3-6 kalimat jelas, sebut istilah penting)}}],"mindmap":{{"label":str,"children":[{{"label":str '
    '(maks 4 kata),"children":[{{"label":str (maks 4 kata)}}]}}]}}}}. Bab 4-10. '
    "Mindmap: 4-8 cabang, tiap cabang 2-4 anak."
)
PROMPT_SOAL = (
    "{d}\nBuat 25 soal pilihan ganda Bahasa Indonesia, fokus: {f}. Jangan ada soal kembar. "
    'Balas JSON array: [{{"q":str,"o":[4 pilihan],"a":indeks jawaban benar 0-3,"e":penjelasan singkat}}]'
)


@app.post("/api/proses")
def proses():
    u = user_now()
    if not u:
        return jsonify(error="Silakan masuk dulu."), 401
    teks = (request.form.get("teks") or "").strip()
    yt = (request.form.get("yt") or "").strip()
    f = request.files.get("file")
    ada_file = bool(f and f.filename)
    if not (teks or yt or ada_file):
        return jsonify(error="Isi materi, unggah file, atau tempel tautan YouTube."), 400

    hari = time.strftime("%Y-%m-%d")
    db().execute("insert or ignore into pakai values(?,?,0)", (u["id"], hari))
    n = db().execute("select n from pakai where user_id=? and hari=?", (u["id"], hari)).fetchone()["n"]
    if n >= BATAS_HARIAN:
        return jsonify(error=f"Batas {BATAS_HARIAN} materi per hari tercapai. Coba lagi besok."), 429

    try:
        if yt or ada_file:
            teks = f"{teks}\n\n{ekstrak(f, yt)}".strip()
        teks = teks[:60000]
        if not teks:
            raise ValueError("Isi file kosong atau tidak terbaca.")
        d = dasar(teks)
        with ThreadPoolExecutor(3) as ex:
            f1 = ex.submit(gemini, PROMPT_UTAMA.format(d=d))
            f2 = ex.submit(gemini, PROMPT_SOAL.format(d=d, f="definisi dan konsep dasar"))
            f3 = ex.submit(gemini, PROMPT_SOAL.format(d=d, f="penerapan, analisis, dan sebab-akibat"))
            hasil, a, b = f1.result(), f2.result(), f3.result()
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        return jsonify(error=f"Gagal memanggil AI: {e}"), 502

    lihat, soal = set(), []
    for x in [*a, *b]:
        if isinstance(x, dict) and x.get("q") and len(x.get("o", [])) == 4 and x["q"] not in lihat:
            lihat.add(x["q"])
            soal.append(x)
    hasil["quiz"] = soal[:50]

    db().execute("update pakai set n=n+1 where user_id=? and hari=?", (u["id"], hari))
    db().execute("insert or replace into hasil values(?,?)", (u["id"], json.dumps(hasil)))
    db().commit()
    return jsonify(hasil)


@app.get("/api/hasil")
def hasil_terakhir():
    u = user_now()
    if not u:
        return jsonify(None), 401
    r = db().execute("select data from hasil where user_id=?", (u["id"],)).fetchone()
    return jsonify(json.loads(r["data"]) if r else None)


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG") == "1", port=int(os.getenv("PORT", "5000")))
import fitur  # fitur tambahan

import fitur  # fitur tambahan
