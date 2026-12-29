import hashlib
import hmac
import io
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

try:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    REPORTLAB_OK = True
except ImportError:
    REPORTLAB_OK = False

APP_DIR = Path(__file__).resolve().parent
DB_PATH = APP_DIR / "eco_point_yrc.db"
LEVELS_DEFAULT = {"Bronze": 50, "Silver": 100, "Gold": 200}
WASTE_RATES = {
    "ขวดพลาสติก": 2,
    "กระป๋องอะลูมิเนียม": 3,
    "กระดาษ/ลัง": 5,
    "ขวดแก้ว": 2,
}


# --------------------------- Database ---------------------------

def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 240_000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, digest = stored.split("$", 1)
        candidate = hash_password(password, salt).split("$", 1)[1]
        return hmac.compare_digest(candidate, digest)
    except Exception:
        return False


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin','student')),
            student_id INTEGER,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS students (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            class_name TEXT NOT NULL,
            student_no INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(class_name, student_no)
        );
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL REFERENCES students(id),
            plastic_bottles REAL NOT NULL DEFAULT 0,
            cans REAL NOT NULL DEFAULT 0,
            paper_kg REAL NOT NULL DEFAULT 0,
            glass_bottles REAL NOT NULL DEFAULT 0,
            earned_points INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            created_by INTEGER
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """)
        if not conn.execute("SELECT id FROM users WHERE username='admin'").fetchone():
            conn.execute(
                "INSERT INTO users(username,password_hash,role,created_at) VALUES(?,?,?,?)",
                ("admin", hash_password("YRCadmin@1234"), "admin", datetime.now().isoformat(timespec="seconds"))
            )
        for key, value in LEVELS_DEFAULT.items():
            conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (f"level_{key}", str(value)))


def get_levels():
    with db() as conn:
        rows = conn.execute("SELECT key,value FROM settings WHERE key LIKE 'level_%'").fetchall()
    levels = {r["key"].replace("level_", ""): int(r["value"]) for r in rows}
    return levels or LEVELS_DEFAULT.copy()


def level_for(points: int, levels=None):
    levels = levels or get_levels()
    if points >= levels.get("Gold", 200):
        return "Gold"
    if points >= levels.get("Silver", 100):
        return "Silver"
    if points >= levels.get("Bronze", 50):
        return "Bronze"
    return "นักแยกขยะมือใหม่"


def login_user(username, password):
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username=? AND active=1", (username.strip(),)
        ).fetchone()
    if row and verify_password(password, row["password_hash"]):
        return dict(row)
    return None


def create_student(full_name, class_name, student_no, username, password):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO students(full_name,class_name,student_no) VALUES(?,?,?)",
            (full_name.strip(), class_name, int(student_no))
        )
        sid = cur.lastrowid
        conn.execute(
            "INSERT INTO users(username,password_hash,role,student_id,created_at) VALUES(?,?,?,?,?)",
            (username.strip(), hash_password(password), "student", sid, datetime.now().isoformat(timespec="seconds"))
        )
    return sid


def get_students(active_only=True):
    sql = "SELECT * FROM students" + (" WHERE active=1" if active_only else "") + " ORDER BY class_name, student_no"
    with db() as conn:
        rows = conn.execute(sql).fetchall()
    return pd.DataFrame([dict(r) for r in rows])


def get_student(student_id):
    with db() as conn:
        row = conn.execute("SELECT * FROM students WHERE id=?", (student_id,)).fetchone()
    return dict(row) if row else None


def get_total(student_id):
    with db() as conn:
        row = conn.execute("SELECT COALESCE(SUM(earned_points),0) AS total FROM transactions WHERE student_id=?", (student_id,)).fetchone()
    return int(row["total"])


def add_transaction(student_id, plastic, cans, paper, glass, created_by):
    points = int(plastic * 2 + cans * 3 + paper * 5 + glass * 2)
    if points <= 0:
        raise ValueError("กรุณาระบุจำนวนขยะอย่างน้อย 1 รายการ")
    with db() as conn:
        conn.execute("""
            INSERT INTO transactions(student_id,plastic_bottles,cans,paper_kg,glass_bottles,earned_points,created_at,created_by)
            VALUES(?,?,?,?,?,?,?,?)
        """, (student_id, plastic, cans, paper, glass, points, datetime.now().isoformat(timespec="seconds"), created_by))
    return points, get_total(student_id)


def get_transactions(student_id=None):
    query = """
    SELECT t.id, s.full_name AS 'ชื่อ-สกุล', s.class_name AS 'ชั้น', s.student_no AS 'เลขที่',
           t.plastic_bottles AS 'ขวดพลาสติก (ชิ้น)', t.cans AS 'กระป๋อง (ชิ้น)',
           t.paper_kg AS 'กระดาษ (กก.)', t.glass_bottles AS 'ขวดแก้ว (ขวด)',
           t.earned_points AS 'แต้มครั้งนี้', t.created_at AS 'วันที่บันทึก'
    FROM transactions t JOIN students s ON s.id=t.student_id
    """
    params = ()
    if student_id is not None:
        query += " WHERE t.student_id=?"
        params = (student_id,)
    query += " ORDER BY t.id DESC"
    with db() as conn:
        rows = conn.execute(query, params).fetchall()
    return pd.DataFrame([dict(r) for r in rows])


def get_student_summary():
    with db() as conn:
        rows = conn.execute("""
        SELECT s.id, s.full_name AS 'ชื่อ-สกุล', s.class_name AS 'ชั้น', s.student_no AS 'เลขที่',
               COALESCE(SUM(t.earned_points),0) AS 'คะแนนสะสม'
        FROM students s LEFT JOIN transactions t ON t.student_id=s.id
        WHERE s.active=1 GROUP BY s.id ORDER BY 'คะแนนสะสม' DESC
        """).fetchall()
    frame = pd.DataFrame([dict(r) for r in rows])
    if not frame.empty:
        frame["ระดับรางวัล"] = frame["คะแนนสะสม"].apply(level_for)
    return frame


# --------------------------- UI ---------------------------

st.set_page_config(page_title="Eco-Point YRC School", page_icon="♻️", layout="wide")
init_db()

st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Prompt:wght@300;400;500;600;700;800&display=swap');
:root { --eco:#167447; --eco-dark:#105637; --eco-soft:#e9f7ed; --ink:#173b2b; --muted:#6b8174; }
html, body, [class*="css"] {font-family:'Prompt',sans-serif;}
.stApp {background:radial-gradient(circle at 8% 5%,#e7f9d9 0,transparent 27%),radial-gradient(circle at 92% 8%,#e2f2ff 0,transparent 26%),linear-gradient(145deg,#f7fcf6 0%,#f5f8fb 58%,#fffdf5 100%);color:var(--ink);}
[data-testid="stHeader"] {background:rgba(247,252,246,.72);backdrop-filter:blur(12px);}
.block-container {max-width:1280px;padding-top:2rem;padding-bottom:3rem;}
.hero {position:relative;overflow:hidden;padding:27px 32px;border-radius:26px;background:linear-gradient(112deg,#d8f69a 0%,#b8efc7 48%,#d8efff 100%);border:1px solid #cce8cb;box-shadow:0 12px 32px rgba(25,94,56,.10);margin-bottom:22px;color:#104b32;}
.hero:after {content:'♻';position:absolute;right:28px;top:-24px;font-size:112px;line-height:1;opacity:.11;transform:rotate(-13deg);}
.hero:before {content:'🌱  🍃  🌎';position:absolute;right:30px;bottom:16px;font-size:25px;letter-spacing:8px;opacity:.62;white-space:nowrap;}
.icon-pill {display:inline-flex;align-items:center;justify-content:center;width:38px;height:38px;border-radius:13px;background:linear-gradient(145deg,#e5f7e8,#d9efff);font-size:21px;margin-right:9px;box-shadow:inset 0 0 0 1px #d3e9d7;}
.section-title {display:flex;align-items:center;gap:10px;margin:8px 0 14px;color:#174b33;font-size:1.22rem;font-weight:750;}
.section-icon {display:inline-flex;width:42px;height:42px;align-items:center;justify-content:center;border-radius:14px;background:linear-gradient(145deg,#e4f6d8,#dff2ee);font-size:23px;box-shadow:0 4px 12px rgba(30,100,60,.08);}
.eco-note {border:1px solid #d7ead9;background:linear-gradient(110deg,#f0fae9,#f0f8ff);border-radius:16px;padding:13px 16px;color:#315b42;margin:10px 0 16px;}
[data-testid='stSidebar'] [data-testid='stMarkdownContainer'] p {color:#426650;}
[data-testid='stSidebar'] [role='radiogroup'] label p {font-weight:550;}
.hero h1 {font-size:clamp(1.55rem,3vw,2.25rem);margin:0;font-weight:800;letter-spacing:-.5px;}
.hero p {margin:8px 0 0;color:#38634b;font-size:.98rem;}
.metric {background:linear-gradient(145deg,#fff,#f7fcf8);border:1px solid #dcecdf;border-radius:20px;padding:18px 19px;min-height:112px;box-shadow:0 7px 22px rgba(30,82,53,.055);transition:transform .18s ease,box-shadow .18s ease;}
.metric:hover {transform:translateY(-2px);box-shadow:0 12px 26px rgba(30,82,53,.10);}
.metric-label {color:#6c8375;font-size:.88rem;font-weight:500;}
.metric-value {font-size:1.85rem;font-weight:800;color:#17643f;margin-top:5px;line-height:1.25;}
.panel {background:rgba(255,255,255,.88);border:1px solid #dcebdc;border-radius:20px;padding:19px 22px;margin:9px 0 17px;box-shadow:0 7px 22px rgba(30,82,53,.045);}
h1,h2,h3,h4 {color:#174b33;letter-spacing:-.2px;}
h2 {font-weight:700!important;} h3,h4 {font-weight:650!important;}
[data-testid="stSidebar"] {background:linear-gradient(180deg,#eaf7e9 0%,#f4faf2 100%);border-right:1px solid #d7e9d7;}
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] h2 {color:#145b39;font-weight:800;}
[data-testid="stSidebar"] [role="radiogroup"] label {padding:8px 10px;border-radius:11px;margin:2px 0;}
[data-testid="stSidebar"] [role="radiogroup"] label:hover {background:#dff1df;}
.stButton>button,.stFormSubmitButton>button,.stDownloadButton>button {border:0;border-radius:13px;background:linear-gradient(100deg,#19784a,#4db66a);color:white;font-weight:650;min-height:43px;box-shadow:0 4px 12px rgba(30,120,72,.15);transition:all .18s ease;}
.stButton>button:hover,.stFormSubmitButton>button:hover,.stDownloadButton>button:hover {color:white;background:linear-gradient(100deg,#125d39,#319b55);transform:translateY(-1px);box-shadow:0 7px 16px rgba(30,120,72,.2);border:0;}
.stTextInput input,.stNumberInput input,.stSelectbox div[data-baseweb="select"]>div {border-radius:12px!important;border-color:#d6e5d9!important;background:#fff!important;}
.stTextInput input:focus,.stNumberInput input:focus {border-color:#4ca96a!important;box-shadow:0 0 0 2px #4ca96a22!important;}
[data-testid="stForm"] {background:rgba(255,255,255,.76);border:1px solid #deebdf;border-radius:18px;padding:18px 20px;}
[data-testid="stDataFrame"] {border:1px solid #dce9de;border-radius:14px;overflow:hidden;}
[data-testid="stAlert"] {border-radius:14px;}
[data-testid="stProgressBar"] > div {border-radius:99px;}
hr {border-color:#dce9de!important;}
[data-testid="stMetric"] {background:#fff;border:1px solid #dcebdc;border-radius:16px;padding:14px;}
@media (max-width: 700px) {.block-container{padding:1rem .8rem 2rem}.hero{padding:21px 20px}.hero:after{font-size:75px;right:12px;top:-8px}.hero:before{font-size:17px;right:12px;bottom:8px;letter-spacing:2px}.section-icon{width:36px;height:36px;font-size:20px}.metric{min-height:95px;padding:13px}.metric-value{font-size:1.5rem}}
</style>
""", unsafe_allow_html=True)


def metric(label, value, suffix=""):
    st.markdown(f'<div class="metric"><div class="metric-label">{label}</div><div class="metric-value">{value}<span style="font-size:.95rem">{suffix}</span></div></div>', unsafe_allow_html=True)


def certificate_pdf(student, points):
    if not REPORTLAB_OK:
        raise RuntimeError("ไม่พบ reportlab กรุณาติดตั้งด้วย pip install reportlab")
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=48, leftMargin=48, topMargin=45, bottomMargin=45)
    styles = getSampleStyleSheet()
    # Thai font: use a local TTF if one is present; fallback to Helvetica if not.
    font_name = "Helvetica"
    candidates = [
        APP_DIR / "THSarabunNew.ttf",
        APP_DIR / "Sarabun-Regular.ttf",
        Path("/usr/share/fonts/truetype/tlwg/Garuda.ttf"),
    ]
    for candidate in candidates:
        if candidate.exists():
            try:
                pdfmetrics.registerFont(TTFont("ThaiFont", str(candidate)))
                font_name = "ThaiFont"
                break
            except Exception:
                pass
    title_style = ParagraphStyle("CertTitle", parent=styles["Title"], fontName=font_name, fontSize=29, leading=38, alignment=TA_CENTER, textColor=colors.HexColor("#17643f"))
    body_style = ParagraphStyle("CertBody", parent=styles["Normal"], fontName=font_name, fontSize=17, leading=27, alignment=TA_CENTER)
    small_style = ParagraphStyle("CertSmall", parent=styles["Normal"], fontName=font_name, fontSize=12, leading=18, alignment=TA_CENTER, textColor=colors.HexColor("#557060"))
    story = [
        Spacer(1, 28),
        Paragraph("♻ ECO-POINT YRC SCHOOL", title_style),
        Spacer(1, 10),
        Paragraph("ประกาศเกียรติคุณ", title_style),
        Spacer(1, 20),
        Paragraph("มอบให้แก่", body_style),
        Spacer(1, 8),
        Paragraph(f"<b>{student['full_name']}</b>", title_style),
        Spacer(1, 8),
        Paragraph(f"นักเรียนชั้น {student['class_name']} เลขที่ {student['student_no']}", body_style),
        Spacer(1, 14),
        Paragraph(f"เพื่อแสดงว่าเป็นผู้ร่วมส่งเสริมการคัดแยกขยะและรักษาสิ่งแวดล้อม โดยสะสมได้ {points} คะแนน", body_style),
        Spacer(1, 12),
        Paragraph(f"ระดับรางวัล {level_for(points)}", body_style),
        Spacer(1, 30),
        Paragraph("โรงเรียนยุพราชวิทยาลัย", body_style),
        Spacer(1, 8),
        Paragraph(f"ออกให้ ณ วันที่ {datetime.now().strftime('%d/%m/%Y')}", small_style),
    ]
    doc.build(story)
    return buffer.getvalue()


# Login screen
if "user" not in st.session_state:
    st.markdown("""
    <div class="hero"><h1>🌿 ♻️ Eco-Point YRC School</h1>
    <p>ระบบสะสมคะแนนการคัดแยกขยะ · โรงเรียนยุพราชวิทยาลัย</p></div>
    """, unsafe_allow_html=True)
    left, center, right = st.columns([1, 1.2, 1])
    with center:
        st.markdown('<div class="panel">', unsafe_allow_html=True)
        st.markdown('<div class="section-title"><span class="section-icon">🔐</span>เข้าสู่ระบบสมาชิก</div>', unsafe_allow_html=True)
        with st.form("login"):
            username = st.text_input("ชื่อผู้ใช้")
            password = st.text_input("รหัสผ่าน", type="password")
            go = st.form_submit_button("เข้าสู่ระบบ", type="primary", use_container_width=True)
        if go:
            user = login_user(username, password)
            if user:
                st.session_state["user"] = user
                st.rerun()
            else:
                st.error("ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง หรือบัญชีถูกระงับ")
        st.markdown('</div>', unsafe_allow_html=True)
        st.caption("สำหรับผู้ดูแลระบบ: ใช้บัญชีที่ได้รับจากผู้ดูแลโครงการ และเปลี่ยนรหัสผ่านทันทีหลังเข้าสู่ระบบครั้งแรก")
    st.stop()

user = st.session_state["user"]
with st.sidebar:
    st.markdown("## 🌿 Eco-Point YRC")
    st.markdown('<div class="eco-note">♻️ <b>แยกขยะให้ถูกวิธี</b><br><small>สะสมแต้ม สร้างโลกสีเขียวไปด้วยกัน</small></div>', unsafe_allow_html=True)
    st.caption(f"เข้าสู่ระบบ: {user['username']} · {'ผู้ดูแลระบบ' if user['role']=='admin' else 'นักเรียน'}")
    if user["role"] == "admin":
        menu = st.radio("เมนู", ["🏡 ภาพรวมกิจกรรม", "♻️ บันทึกการแยกขยะ", "🎓 จัดการนักเรียน", "🏅 ตารางคะแนนและประวัติ", "🛠️ ตั้งค่าระบบ / สำรองข้อมูล", "🔒 เปลี่ยนรหัสผ่าน"])
    else:
        menu = st.radio("เมนู", ["🌟 คะแนนสะสมของฉัน", "🔒 เปลี่ยนรหัสผ่าน"])
    st.divider()
    if st.button("ออกจากระบบ", use_container_width=True):
        del st.session_state["user"]
        st.rerun()

st.markdown("""
<div class="hero"><h1>🌿 ♻️ Eco-Point YRC School</h1>
<p>แยกขยะวันนี้ สร้างโลกที่ดีในวันหน้า · โรงเรียนยุพราชวิทยาลัย</p></div>
""", unsafe_allow_html=True)

if menu == "🏡 ภาพรวมกิจกรรม":
    summary = get_student_summary()
    transactions = get_transactions()
    st.markdown('<div class="section-title"><span class="section-icon">📊</span>ภาพรวมกิจกรรมการคัดแยกขยะ</div>', unsafe_allow_html=True)
    count_students = len(summary)
    total_points = int(summary["คะแนนสะสม"].sum()) if not summary.empty else 0
    levels = get_levels()
    champion = int((summary["คะแนนสะสม"] >= levels["Bronze"]).sum()) if not summary.empty else 0
    a,b,c,d = st.columns(4)
    with a: metric("นักเรียนในระบบ", count_students, " คน")
    with b: metric("คะแนนสะสมรวม", total_points, " แต้ม")
    with c: metric("ผู้ได้รับเหรียญ Bronze ขึ้นไป", champion, " คน")
    with d: metric("รายการบันทึก", len(transactions), " ครั้ง")
    if not summary.empty:
        st.markdown("#### 🥇 10 อันดับผู้พิทักษ์โลก")
        top = summary.sort_values("คะแนนสะสม", ascending=False).head(10).copy()
        top.insert(0, "อันดับ", range(1, len(top)+1))
        st.dataframe(top[["อันดับ","ชื่อ-สกุล","ชั้น","เลขที่","คะแนนสะสม","ระดับรางวัล"]], use_container_width=True, hide_index=True)
        st.markdown("#### 🏫 คะแนนสะสมแยกตามห้องเรียน")
        by_class = summary.groupby("ชั้น", as_index=False)["คะแนนสะสม"].sum().sort_values("ชั้น")
        st.bar_chart(by_class.set_index("ชั้น"))
    else:
        st.info("ยังไม่มีข้อมูลนักเรียน เริ่มต้นโดยเพิ่มรายชื่อนักเรียนในเมนู “จัดการนักเรียน”")

elif menu == "♻️ บันทึกการแยกขยะ":
    st.markdown('<div class="section-title"><span class="section-icon">♻️</span>บันทึกการนำขยะมาแยก</div>', unsafe_allow_html=True)
    students = get_students()
    if students.empty:
        st.warning("ยังไม่มีรายชื่อนักเรียน กรุณาเพิ่มนักเรียนก่อน")
    else:
        options = {f"{r.full_name} · {r.class_name} เลขที่ {r.student_no}": int(r.id) for r in students.itertuples()}
        with st.form("record_form"):
            selected = st.selectbox("เลือกนักเรียน", list(options.keys()))
            st.markdown("#### ระบุจำนวนขยะ")
            x,y = st.columns(2)
            with x:
                plastic = st.number_input("🧴 ขวดพลาสติก (ชิ้น) · 2 แต้ม/ชิ้น", min_value=0, step=1)
                cans = st.number_input("🥫 กระป๋องอะลูมิเนียม (ชิ้น) · 3 แต้ม/ชิ้น", min_value=0, step=1)
            with y:
                paper = st.number_input("📄 กระดาษ/ลัง (กก.) · 5 แต้ม/กก.", min_value=0.0, step=0.5)
                glass = st.number_input("🍾 ขวดแก้ว (ขวด) · 2 แต้ม/ขวด", min_value=0, step=1)
            preview = int(plastic*2+cans*3+paper*5+glass*2)
            st.markdown(f'<div class="panel"><b>คะแนนที่คำนวณได้: <span style="color:#17643f;font-size:1.5rem">{preview} แต้ม</span></b></div>', unsafe_allow_html=True)
            save = st.form_submit_button("♻️ บันทึกคะแนน", type="primary", use_container_width=True)
        if save:
            try:
                earned, total = add_transaction(options[selected], plastic, cans, paper, glass, user["id"])
                st.success(f"บันทึกแล้ว +{earned} แต้ม · คะแนนสะสม {total} แต้ม")
                if level_for(total) != "นักแยกขยะมือใหม่":
                    st.balloons()
                    st.success(f"🏅 ยินดีด้วย! ได้รับระดับ {level_for(total)}")
            except ValueError as e:
                st.warning(str(e))

elif menu == "🎓 จัดการนักเรียน":
    st.markdown('<div class="section-title"><span class="section-icon">🎓</span>จัดการข้อมูลนักเรียนและบัญชีเข้าใช้งาน</div>', unsafe_allow_html=True)
    with st.expander("➕ เพิ่มนักเรียนและสร้างบัญชีผู้ใช้", expanded=True):
        with st.form("add_student"):
            a,b,c = st.columns([2,1,1])
            with a: full_name = st.text_input("ชื่อ-สกุล")
            with b: class_name = st.selectbox("ชั้นเรียน", ["ม.1","ม.2","ม.3","ม.4","ม.5","ม.6"])
            with c: student_no = st.number_input("เลขที่", min_value=1, max_value=60, value=1)
            d,e = st.columns(2)
            with d: username = st.text_input("ชื่อผู้ใช้สำหรับเข้าสู่ระบบ")
            with e: password = st.text_input("รหัสผ่านเริ่มต้น", type="password")
            add = st.form_submit_button("เพิ่มนักเรียน", type="primary")
        if add:
            if not all([full_name.strip(), username.strip(), password]):
                st.error("กรุณากรอกข้อมูลให้ครบทุกช่อง")
            elif len(password) < 8:
                st.error("รหัสผ่านต้องมีอย่างน้อย 8 ตัวอักษร")
            else:
                try:
                    create_student(full_name, class_name, student_no, username, password)
                    st.success("เพิ่มนักเรียนและสร้างบัญชีเรียบร้อยแล้ว")
                except sqlite3.IntegrityError:
                    st.error("เลขที่ในชั้นเรียนนี้ซ้ำ หรือชื่อผู้ใช้นี้มีอยู่แล้ว")
    students = get_students()
    if not students.empty:
        st.markdown("#### รายชื่อนักเรียนในระบบ")
        st.dataframe(students[["full_name","class_name","student_no"]].rename(columns={"full_name":"ชื่อ-สกุล","class_name":"ชั้น","student_no":"เลขที่"}), use_container_width=True, hide_index=True)
        with st.expander("⛔ ระงับบัญชีนักเรียน"):
            student_opts = {f"{r.full_name} · {r.class_name} เลขที่ {r.student_no}": int(r.id) for r in students.itertuples()}
            chosen = st.selectbox("เลือกนักเรียนที่ต้องการระงับ", list(student_opts.keys()))
            if st.button("ระงับบัญชีที่เลือก"):
                with db() as conn:
                    conn.execute("UPDATE students SET active=0 WHERE id=?", (student_opts[chosen],))
                    conn.execute("UPDATE users SET active=0 WHERE student_id=?", (student_opts[chosen],))
                st.success("ระงับบัญชีแล้ว (ข้อมูลคะแนนเดิมยังคงอยู่)")
                st.rerun()

elif menu == "🏅 ตารางคะแนนและประวัติ":
    st.markdown('<div class="section-title"><span class="section-icon">🏆</span>ตารางคะแนนสะสมและประวัติ</div>', unsafe_allow_html=True)
    summary = get_student_summary()
    if summary.empty:
        st.info("ยังไม่มีข้อมูล")
    else:
        class_filter = st.selectbox("กรองตามห้องเรียน", ["ทุกห้อง"] + sorted(summary["ชั้น"].unique().tolist()))
        filtered = summary if class_filter == "ทุกห้อง" else summary[summary["ชั้น"] == class_filter]
        ranked = filtered.sort_values("คะแนนสะสม", ascending=False).reset_index(drop=True)
        ranked.insert(0, "อันดับ", range(1, len(ranked)+1))
        st.dataframe(ranked[["อันดับ","ชื่อ-สกุล","ชั้น","เลขที่","คะแนนสะสม","ระดับรางวัล"]], use_container_width=True, hide_index=True)
        st.download_button("⬇️ ดาวน์โหลดตารางคะแนน CSV", ranked.to_csv(index=False).encode("utf-8-sig"), "eco_point_leaderboard.csv", "text/csv")
    st.markdown("#### 📚 รายการบันทึกการแยกขยะ")
    transactions = get_transactions()
    if not transactions.empty:
        st.dataframe(transactions, use_container_width=True, hide_index=True)
        st.download_button("⬇️ ดาวน์โหลดรายการทั้งหมด CSV", transactions.to_csv(index=False).encode("utf-8-sig"), "eco_point_transactions.csv", "text/csv")

elif menu == "🛠️ ตั้งค่าระบบ / สำรองข้อมูล":
    st.markdown('<div class="section-title"><span class="section-icon">⚙️</span>ตั้งค่าเกณฑ์เหรียญรางวัล</div>', unsafe_allow_html=True)
    levels = get_levels()
    with st.form("level_settings"):
        a,b,c = st.columns(3)
        with a: bronze = st.number_input("🥉 Bronze (แต้ม)", min_value=1, value=levels.get("Bronze",50))
        with b: silver = st.number_input("🥈 Silver (แต้ม)", min_value=2, value=levels.get("Silver",100))
        with c: gold = st.number_input("🥇 Gold (แต้ม)", min_value=3, value=levels.get("Gold",200))
        update = st.form_submit_button("บันทึกเกณฑ์รางวัล", type="primary")
    if update:
        if not bronze < silver < gold:
            st.error("กำหนดคะแนนให้เรียงจากน้อยไปมาก: Bronze < Silver < Gold")
        else:
            with db() as conn:
                for key,val in [("Bronze",bronze),("Silver",silver),("Gold",gold)]:
                    conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (f"level_{key}",str(val)))
            st.success("บันทึกเกณฑ์รางวัลแล้ว")
            st.rerun()
    st.markdown("#### 💾 สำรองฐานข้อมูล")
    st.caption("ดาวน์โหลดไฟล์ฐานข้อมูล SQLite เพื่อเก็บสำรองข้อมูลนักเรียนและคะแนนทั้งหมด")
    if DB_PATH.exists():
        st.download_button("⬇️ ดาวน์โหลดไฟล์สำรอง eco_point_yrc.db", DB_PATH.read_bytes(), "eco_point_yrc_backup.db", "application/octet-stream")
    st.markdown("#### 📄 ส่งออกข้อมูล")
    all_tx = get_transactions()
    if not all_tx.empty:
        st.download_button("⬇️ ส่งออกข้อมูลคะแนนทั้งหมด CSV", all_tx.to_csv(index=False).encode("utf-8-sig"), "eco_point_yrc_export.csv", "text/csv")

elif menu == "🌟 คะแนนสะสมของฉัน":
    student = get_student(user["student_id"])
    if not student:
        st.error("ไม่พบข้อมูลนักเรียนที่เชื่อมกับบัญชีนี้")
    else:
        total = get_total(student["id"])
        current_level = level_for(total)
        st.markdown(f'<div class="section-title"><span class="section-icon">👋</span>สวัสดี {student["full_name"]}</div>', unsafe_allow_html=True)
        st.caption(f"{student['class_name']} · เลขที่ {student['student_no']}")
        a,b,c = st.columns(3)
        with a: metric("คะแนนสะสม", total, " แต้ม")
        with b: metric("ระดับรางวัล", current_level)
        with c: metric("รายการที่บันทึก", len(get_transactions(student["id"])), " ครั้ง")
        levels = get_levels()
        next_level = next(((k,v) for k,v in sorted(levels.items(), key=lambda x:x[1]) if total < v), None)
        if next_level:
            st.info(f"อีก {next_level[1]-total} แต้ม จะถึงระดับ {next_level[0]}")
            st.progress(min(total/next_level[1],1.0))
        else:
            st.success("🏆 ยอดเยี่ยม! คุณได้รับระดับ Gold แล้ว")
        history = get_transactions(student["id"])
        st.markdown("#### 🗂️ ประวัติการแยกขยะของฉัน")
        if history.empty:
            st.info("ยังไม่มีรายการสะสมคะแนน")
        else:
            st.dataframe(history.drop(columns=["ชื่อ-สกุล","ชั้น","เลขที่"]), use_container_width=True, hide_index=True)
        st.markdown("#### 🎓 ใบประกาศเกียรติคุณ")
        if total >= levels["Bronze"]:
            if REPORTLAB_OK:
                try:
                    pdf = certificate_pdf(student, total)
                    st.download_button("⬇️ ดาวน์โหลดใบประกาศเกียรติคุณ PDF", pdf, f"certificate_{student['class_name']}_{student['student_no']}.pdf", "application/pdf")
                except Exception as exc:
                    st.warning(f"สร้าง PDF ไม่สำเร็จ: {exc}")
            else:
                st.warning("ต้องติดตั้ง reportlab ก่อนจึงจะดาวน์โหลดใบประกาศ PDF ได้")
        else:
            st.caption(f"สะสมให้ครบ {levels['Bronze']} แต้ม เพื่อปลดล็อกใบประกาศเกียรติคุณ")

elif menu == "🔑 เปลี่ยนรหัสผ่าน":
    st.markdown('<div class="section-title"><span class="section-icon">🔐</span>เปลี่ยนรหัสผ่าน</div>', unsafe_allow_html=True)
    with st.form("change_password"):
        old = st.text_input("รหัสผ่านปัจจุบัน", type="password")
        new = st.text_input("รหัสผ่านใหม่ (อย่างน้อย 8 ตัวอักษร)", type="password")
        confirm = st.text_input("ยืนยันรหัสผ่านใหม่", type="password")
        change = st.form_submit_button("เปลี่ยนรหัสผ่าน", type="primary")
    if change:
        with db() as conn:
            row = conn.execute("SELECT password_hash FROM users WHERE id=?", (user["id"],)).fetchone()
            if not row or not verify_password(old, row["password_hash"]):
                st.error("รหัสผ่านปัจจุบันไม่ถูกต้อง")
            elif len(new) < 8:
                st.error("รหัสผ่านใหม่ต้องมีอย่างน้อย 8 ตัวอักษร")
            elif new != confirm:
                st.error("รหัสผ่านใหม่และการยืนยันไม่ตรงกัน")
            else:
                conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new), user["id"]))
                st.success("เปลี่ยนรหัสผ่านเรียบร้อยแล้ว")

