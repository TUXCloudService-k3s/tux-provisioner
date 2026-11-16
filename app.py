"""tux-provisioner 웹 폼 (계획서 12장 ⑧). provision.py의 함수를 부르기만 한다.

학생   : /                  신청 → /requests/<신청 번호> 에서 상태 확인
관리자 : /admin (HTTP Basic)  대기 목록 → 승인(학생 공간 만들기) / 거절
실행   : uvicorn app:app --host 0.0.0.0 --port 8000
환경 변수: TUX_DB (신청을 담는 SQLite 파일), ADMIN_PASSWORD (관리자 비밀번호, Secret에서 넣는다)
"""
import os
import secrets
import sqlite3
from contextlib import closing
from functools import cache
from html import escape

from fastapi import Depends, FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

import provision

DB_PATH = os.environ.get("TUX_DB", "/data/requests.db")   # 볼륨 위의 파일 (계획서 12장 "신청 보관 장소")
JUMP_ADDRESS = "192.168.1.201:30022"                       # 학생이 SSH로 들어오는 입구 (계획서 10장)
STATE_TEXT = {"pending": "승인 대기", "approving": "승인 처리 중", "approved": "승인됨", "rejected": "거절됨"}

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)   # 자동 API 문서는 끈다: 화면 두 개만 연다
basic = HTTPBasic()
api = cache(provision.connect)                            # API 서버 연결은 처음 쓸 때 한 번 만들고 다시 쓴다


def query(sql, *args):
    """SQL 한 문장을 실행하고 (가져온 줄들, 바뀐 줄 수)를 돌려준다. 끝나면 저장하고 닫는다."""
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:   # 두 번째 conn: 문제가 없으면 commit, 오류면 되돌림
        conn.row_factory = sqlite3.Row                      # 줄을 r["user_id"]처럼 이름으로 읽는다
        cursor = conn.execute(sql, args)                    # ? 자리에 값을 따로 넘긴다 (SQL 글에 섞지 않음)
        return cursor.fetchall(), cursor.rowcount


query("""CREATE TABLE IF NOT EXISTS requests (
    id         TEXT PRIMARY KEY,                -- 신청 번호: 짐작할 수 없는 무작위 값
    user_id    TEXT NOT NULL,
    os         TEXT NOT NULL,
    size       TEXT NOT NULL,
    storage    TEXT NOT NULL,                   -- GiB 정수 (글로 보관)
    public_key TEXT NOT NULL,
    state      TEXT NOT NULL DEFAULT 'pending'
               CHECK (state IN ('pending', 'approving', 'approved', 'rejected')),
    message    TEXT NOT NULL DEFAULT '',        -- 승인이 실패했을 때 관리자에게 보일 이유
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)""")


def page(title, body, status_code=200):
    return HTMLResponse(f"<!doctype html><meta charset=utf-8><title>{title}</title><h1>{title}</h1>{body}",
                        status_code)


def options(names):
    return "".join(f"<option>{escape(name)}</option>" for name in names)


def admin(credentials: HTTPBasicCredentials = Depends(basic)):
    """관리자 확인. 비밀번호가 설정되지 않았으면 아무도 들어오지 못한다."""
    password = os.environ.get("ADMIN_PASSWORD", "")
    # compare_digest: 몇 글자째에서 틀렸는지가 응답 시간으로 새지 않게 비교한다
    ok = secrets.compare_digest(credentials.username.encode(), b"admin") & \
        secrets.compare_digest(credentials.password.encode(), password.encode())
    if not password or not ok:
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})


@app.get("/healthz")
def healthz():                                            # Pod가 살아 있는지 쿠버네티스가 묻는 곳
    return "ok"


@app.get("/", response_class=HTMLResponse)
def form():
    low, high = provision.STORAGE_GIB
    sizes = [f"{name} ({s['cpu']} CPU / {s['memory']})" for name, s in provision.SIZES.items()]
    size_options = "".join(f"<option value={escape(name)}>{escape(text)}</option>"
                           for name, text in zip(provision.SIZES, sizes))
    return page("tux-cloud 환경 신청", f"""
<form method=post action=/apply>
<p><label>학번 <input name=user_id required></label>
<p><label>OS <select name=os_name>{options(provision.IMAGES)}</select></label>
<p><label>크기 <select name=size>{size_options}</select></label>
<p><label>스토리지 (GiB) <input name=storage type=number min={low} max={high} value=10 required></label>
<p><label>SSH 공개키 (.pub 파일 내용 한 줄)<br><textarea name=public_key rows=3 cols=80 required></textarea></label>
<p><button>신청</button>
</form>
<p>신청 후 나오는 주소를 저장해 두세요. 상태는 그 주소에서만 볼 수 있습니다.""")


@app.post("/apply")
def apply(user_id: str = Form(), os_name: str = Form(), size: str = Form(), storage: str = Form(),
          public_key: str = Form()):
    try:   # 명령과 같은 검사를 지금 한 번 한다. 크기 확인(노드 남은 양)은 승인할 때 한다
        values = provision.build_values(user_id, os_name, size, storage, public_key)
    except provision.InputError as error:
        return page("신청 실패", f"<p>{escape(str(error))}<p><a href=/>돌아가기</a>", 400)
    request_id = secrets.token_urlsafe(16)                # 128비트 무작위 값
    query("INSERT INTO requests (id, user_id, os, size, storage, public_key) VALUES (?, ?, ?, ?, ?, ?)",
          request_id, user_id, os_name, size, storage.strip(), values["SSH_PUBLIC_KEY"])
    return RedirectResponse(f"/requests/{request_id}", status_code=303)   # 303: 새로 고침해도 다시 제출되지 않음


@app.get("/requests/{request_id}", response_class=HTMLResponse)
def request_status(request_id: str):
    rows, _ = query("SELECT * FROM requests WHERE id = ?", request_id)
    if not rows:
        raise HTTPException(404)
    r = rows[0]
    body = (f"<p>학번 {escape(r['user_id'])} · {escape(r['os'])} · {escape(r['size'])} · {escape(r['storage'])}GiB"
            f"<p>신청 상태: {STATE_TEXT[r['state']]}")
    if r["state"] == "approved":
        name = f"u-dev-{r['user_id']}"
        try:
            text = provision.status(api(), r["user_id"])[1]
        except Exception as error:                         # 공간을 main에서 지웠거나 API 서버에 닿지 않음
            text = f"확인할 수 없음 ({escape(type(error).__name__)})"
        user = provision.IMAGES[r["os"]]["user"]
        target = provision.destination(name).removesuffix(":22")
        body += (f"<p>환경 상태: {escape(text)}"
                 f"<p>접속: <code>ssh -J jump@{JUMP_ADDRESS} {user}@{target}</code>")
    return page("신청 상태", body + "<p>이 주소를 저장해 두세요.")


@app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(admin)])
def admin_list():
    rows, _ = query("SELECT * FROM requests WHERE state IN ('pending', 'approving') ORDER BY created_at")
    lines = "".join(
        f"<tr><td>{escape(r['created_at'])}<td>{escape(r['user_id'])}<td>{escape(r['os'])}<td>{escape(r['size'])}"
        f"<td>{escape(r['storage'])}GiB<td>{STATE_TEXT[r['state']]}<td>{escape(r['message'])}"
        f"<td><form method=post action=/admin/{r['id']}/approve><button>승인</button></form>"
        f"<form method=post action=/admin/{r['id']}/reject><button>거절</button></form>"
        for r in rows)
    return page("승인 대기", "<table border=1><tr><th>신청 시각 (UTC)<th>학번<th>OS<th>크기<th>스토리지<th>상태<th>메모<th>"
                f"{lines}</table>" if rows else "<p>대기 중인 신청이 없습니다.")


# ponytail: 관리자 POST에 CSRF 확인이 없다 (브라우저가 Basic 비밀번호를 자동으로 다시 보냄).
#           HTTPS와 실제 관리자 로그인을 붙일 때 함께 막는다 (계획서 12장).
@app.post("/admin/{request_id}/approve", dependencies=[Depends(admin)])
def approve(request_id: str):
    # 먼저 '처리 중'으로 바꾼다. 버튼을 두 번 눌러도 두 번째는 바뀐 줄이 0이라 아무것도 하지 않는다.
    # ponytail: 처리 도중 Pod가 죽으면 '처리 중'에 머문다. 그런 일이 생기면 DB에서 pending으로 되돌린다.
    _, changed = query("UPDATE requests SET state = 'approving', message = '' WHERE id = ? AND state = 'pending'",
                       request_id)
    if changed:
        r = query("SELECT * FROM requests WHERE id = ?", request_id)[0][0]
        try:
            values = provision.build_values(r["user_id"], r["os"], r["size"], r["storage"], r["public_key"])
            objects = provision.render(provision.TEMPLATES_DIR, values)
            provision.check_capacity(api(), objects)       # 신청과 승인 사이에 자리가 바뀌었을 수 있다
            provision.create(api(), objects, values["SSH_PUBLIC_KEY"])   # 실패하면 create가 스스로 되돌린다
        except Exception as error:                          # 대기로 되돌리고 이유를 남긴다. 관리자가 다시 승인·거절
            query("UPDATE requests SET state = 'pending', message = ? WHERE id = ?", str(error)[:300], request_id)
        else:
            query("UPDATE requests SET state = 'approved' WHERE id = ?", request_id)
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/{request_id}/reject", dependencies=[Depends(admin)])
def reject(request_id: str):
    query("UPDATE requests SET state = 'rejected' WHERE id = ? AND state = 'pending'", request_id)
    return RedirectResponse("/admin", status_code=303)
