"""Fitur tambahan Study.ai: riwayat materi, tutor AI, profil."""
import json
import time

from flask import jsonify, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import flask_app as fa
from flask_app import app, db, user_now, gemini

BATAS_CHAT = 40  # pesan tutor per hari

with fa.sqlite3.connect(fa.DB) as c:
    c.execute("create table if not exists materi(id integer primary key, user_id integer, judul text, data text, dibuat text)")

# Minta Gemini menambahkan panduan belajar ke hasil utama
fa.PROMPT_UTAMA = fa.PROMPT_UTAMA.replace(
    '"mindmap":',
    '"panduan":{{"poin_kunci":[str (5-8 poin)],"istilah":[{{"kata":str,"arti":str}}],"tips":[str (3 tips belajar)]}},"mindmap":',
    1,
)


@app.after_request
def simpan_riwayat(resp):
    try:
        if request.path == "/api/proses" and resp.status_code == 200 and session.get("uid"):
            d = json.loads(resp.get_data())
            with fa.sqlite3.connect(fa.DB) as c:
                c.execute(
                    "insert into materi(user_id,judul,data,dibuat) values(?,?,?,?)",
                    (session["uid"], d.get("judul", "Tanpa judul"), json.dumps(d), time.strftime("%Y-%m-%d %H:%M")),
                )
    except Exception:
        pass
    return resp


def hitung(u, awalan, batas):
    kunci = awalan + time.strftime("%Y-%m-%d")
    db().execute("insert or ignore into pakai values(?,?,0)", (u["id"], kunci))
    n = db().execute("select n from pakai where user_id=? and hari=?", (u["id"], kunci)).fetchone()["n"]
    if n >= batas:
        return False
    db().execute("update pakai set n=n+1 where user_id=? and hari=?", (u["id"], kunci))
    db().commit()
    return True


@app.get("/api/riwayat")
def riwayat():
    u = user_now()
    if not u:
        return jsonify([]), 401
    r = db().execute("select id,judul,dibuat from materi where user_id=? order by id desc limit 30", (u["id"],)).fetchall()
    return jsonify([dict(x) for x in r])


@app.get("/api/materi/<int:mid>")
def materi_buka(mid):
    u = user_now()
    if not u:
        return jsonify(error="Silakan masuk dulu."), 401
    r = db().execute("select data from materi where id=? and user_id=?", (mid, u["id"])).fetchone()
    if not r:
        return jsonify(error="Materi tidak ditemukan."), 404
    return jsonify(json.loads(r["data"]))


@app.delete("/api/materi/<int:mid>")
def materi_hapus(mid):
    u = user_now()
    if not u:
        return jsonify(error="Silakan masuk dulu."), 401
    db().execute("delete from materi where id=? and user_id=?", (mid, u["id"]))
    db().commit()
    return jsonify(ok=True)


@app.post("/api/tutor")
def tutor():
    u = user_now()
    if not u:
        return jsonify(error="Silakan masuk dulu."), 401
    j = request.get_json(silent=True) or {}
    pesan = (j.get("pesan") or "").strip()[:1000]
    konteks = (j.get("konteks") or "")[:20000]
    if not pesan:
        return jsonify(error="Tulis pertanyaanmu dulu."), 400
    if not hitung(u, "c", BATAS_CHAT):
        return jsonify(error=f"Batas {BATAS_CHAT} pertanyaan per hari tercapai. Coba lagi besok."), 429
    rw = j.get("riwayat") or []
    obrolan = "\n".join(
        f"{'Siswa' if x.get('r') == 'u' else 'Tutor'}: {str(x.get('t'))[:1000]}" for x in rw[-8:] if isinstance(x, dict)
    )
    prompt = (
        "Kamu tutor yang sabar dan ramah. Jawab dalam Bahasa Indonesia, singkat dan jelas, berdasarkan materi berikut. "
        "Jika pertanyaan di luar materi, jawab seperlunya lalu arahkan kembali ke materi.\n\n"
        f"Materi:\n{konteks}\n\nPercakapan sebelumnya:\n{obrolan}\n\nSiswa: {pesan}\nTutor:"
    )
    try:
        jawab = gemini(prompt, json_mode=False)
    except Exception as e:
        return jsonify(error=f"Tutor belum bisa menjawab: {e}"), 502
    return jsonify(jawaban=jawab.strip())


@app.get("/api/saya")
def saya():
    u = user_now()
    if not u:
        return jsonify(error="Silakan masuk dulu."), 401
    hari = time.strftime("%Y-%m-%d")

    def n(k):
        r = db().execute("select n from pakai where user_id=? and hari=?", (u["id"], k)).fetchone()
        return r["n"] if r else 0

    total = db().execute("select count(*) c from materi where user_id=?", (u["id"],)).fetchone()["c"]
    return jsonify(nama=u["name"], email=u["email"], punya_sandi=bool(u["pw"]), materi_hari=n(hari),
                   batas=fa.BATAS_HARIAN, chat_hari=n("c" + hari), batas_chat=BATAS_CHAT, total_materi=total)


@app.post("/api/profil")
def profil():
    u = user_now()
    if not u:
        return jsonify(error="Silakan masuk dulu."), 401
    nama = ((request.get_json(silent=True) or {}).get("nama") or "").strip()[:40]
    if len(nama) < 2:
        return jsonify(error="Nama minimal 2 karakter."), 400
    db().execute("update users set name=? where id=?", (nama, u["id"]))
    db().commit()
    return jsonify(ok=True)


@app.post("/api/sandi")
def sandi():
    u = user_now()
    if not u:
        return jsonify(error="Silakan masuk dulu."), 401
    j = request.get_json(silent=True) or {}
    if len(j.get("baru") or "") < 8:
        return jsonify(error="Kata sandi baru minimal 8 karakter."), 400
    if u["pw"] and not check_password_hash(u["pw"], j.get("lama") or ""):
        return jsonify(error="Kata sandi lama salah."), 400
    db().execute("update users set pw=? where id=?", (generate_password_hash(j["baru"]), u["id"]))
    db().commit()
    return jsonify(ok=True)


@app.post("/api/hapus-akun")
def hapus_akun():
    u = user_now()
    if not u:
        return jsonify(error="Silakan masuk dulu."), 401
    if (request.get_json(silent=True) or {}).get("konfirmasi") != "HAPUS":
        return jsonify(error="Konfirmasi salah."), 400
    for t in ("materi", "hasil", "pakai"):
        db().execute(f"delete from {t} where user_id=?", (u["id"],))
    db().execute("delete from users where id=?", (u["id"],))
    db().commit()
    session.clear()
    return jsonify(ok=True)
