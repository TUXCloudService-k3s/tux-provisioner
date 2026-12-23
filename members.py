"""본인인증.

WebsiteMembers  동아리 홈페이지(TUX-website-back-2)의 로그인 API로 확인한다. TUX_SITE_URL이 있으면 쓴다.
SqliteMembers   홈페이지 없이 시험할 때 쓰는 회원 DB

server.py가 쓰는 것은 두 함수뿐이다.
  authenticate(user_id, password) → Member 또는 None
  find(user_id)                   → Member 또는 None  (요청마다 부른다. 탈퇴·권한 변경이 바로 반영된다)

홈페이지 연결 확인: TUX_SITE_URL=https://tux.cbnu.ac.kr python members.py check   (아무것도 저장하지 않는다)
시험용 회원 추가:  python members.py add --id test --name 홍길동 --email a@b.c [--admin]
"""
import argparse
import getpass
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import urllib.error
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

import provision
from service import Refused

PATH = os.environ.get("TUX_MEMBERS_DB", "/data/members.db")
HASHING = threading.Lock()   # scrypt 한 번에 16MB를 쓴다. 한꺼번에 여러 개가 돌아 Pod 메모리를 넘지 않게 한다


@dataclass(frozen=True)
class Member:
    id: str
    name: str
    email: str
    admin: bool


def hash_password(password, salt):
    with HASHING:
        return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()


class SqliteMembers:
    def __init__(self, path=PATH):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS members (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
                       " email TEXT NOT NULL, admin INTEGER NOT NULL, salt TEXT NOT NULL, password TEXT NOT NULL)")

    def _row(self, user_id):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM members WHERE id = ?", (user_id,)).fetchone()

    def find(self, user_id):
        row = self._row(user_id)
        return row and Member(row["id"], row["name"], row["email"], bool(row["admin"]))

    def authenticate(self, user_id, password):
        row = self._row(user_id)
        # 없는 학번이어도 같은 계산을 한다: 걸린 시간으로 회원인지 알아낼 수 없다
        actual = hash_password(password, row["salt"] if row else "00" * 16)
        if row and secrets.compare_digest(actual, row["password"]):
            return self.find(user_id)
        return None

    def add(self, user_id, name, email, admin, password):
        provision.check_user_id(user_id)
        salt = secrets.token_hex(16)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO members VALUES (?, ?, ?, ?, ?, ?)",
                       (user_id, name, email, int(admin), salt, hash_password(password, salt)))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):   # 비밀번호를 다른 주소로 다시 보내지 않는다
        return None


class WebsiteMembers:
    """비밀번호는 홈페이지에 물어보기만 하고 저장하지 않는다.

    홈페이지의 학번은 회원이 직접 고칠 수 있고 중복도 막지 않는다. 그래서 처음 로그인할 때 '학번 ↔ 홈페이지 회원 번호'를
    묶어 두고, 그 뒤에 어긋나면 거절한다. 묶인 뒤에는 아이디 대신 학번으로도 로그인할 수 있다.
    이름·이메일·권한은 로그인할 때마다 새로 받는다. 탈퇴·차단은 늦어도 세션이 끝날 때(12시간) 반영된다.

    PVC 관리자 = 홈페이지 ADMIN 전원 + admins(환경 변수 TUX_ADMINS의 학번 목록).
    목록으로는 홈페이지 권한을 주지 않고도 PVC 승인만 맡길 학생을 더할 수 있다.
    site_admins=False(환경 변수 TUX_SITE_ADMINS=off)면 홈페이지 ADMIN 표시를 믿지 않고 목록만 쓴다.
    홈페이지 토큰이 위조될 수 있을 때(서명 키 노출 등) 홈페이지 권한이 PVC 관리자 권한으로 번지지 않게 한다.
    - 홈페이지 ADMIN 여부는 로그인할 때 받아 둔다. 홈페이지에서 권한이 바뀌면 다시 로그인해야 반영된다.
    - 목록은 요청마다 다시 보므로, 바꾸고 서버를 다시 시작하면 다시 로그인하지 않아도 바로 반영된다.
    """

    def __init__(self, url, path=PATH, admins=(), site_admins=True):
        parts = urlsplit(url)
        if parts.scheme != "https" and parts.hostname not in ("localhost", "127.0.0.1"):
            raise ValueError("TUX_SITE_URL은 https 주소여야 합니다")
        self.url, self.path = url.rstrip("/"), path
        self.admins = frozenset(provision.check_user_id(a) for a in admins)
        self.site_admins = site_admins
        self.opener = urllib.request.build_opener(NoRedirect)
        if path:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS links (id TEXT PRIMARY KEY, site_id INTEGER NOT NULL UNIQUE,"
                           " username TEXT NOT NULL, name TEXT NOT NULL, email TEXT NOT NULL, admin INTEGER NOT NULL)")

    def ask_site(self, username, password):
        """홈페이지에 로그인해 회원 정보를 받는다. 아이디나 비밀번호가 틀리면 None."""
        body = json.dumps({"username": username, "password": password}).encode()
        login = urllib.request.Request(f"{self.url}/api/auth", body, {"Content-Type": "application/json"})
        try:
            with self.opener.open(login, timeout=10) as response:
                cookies = SimpleCookie()
                for line in response.headers.get_all("Set-Cookie") or []:
                    cookies.load(line)
        except urllib.error.HTTPError as error:
            if error.code in (400, 401):
                return None
            raise
        if "token" not in cookies or not cookies["token"].value:
            raise RuntimeError("홈페이지의 로그인 응답에 token이 없습니다")
        me = urllib.request.Request(f"{self.url}/api/auth", headers={"Cookie": f"token={cookies['token'].value}"})
        with self.opener.open(me, timeout=10) as response:
            user = json.load(response)
        if user["username"] != username:
            raise RuntimeError("홈페이지가 다른 회원의 정보를 돌려주었습니다")
        return user

    def authenticate(self, user_id, password):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT username FROM links WHERE id = ?", (user_id,)).fetchone()
        user = self.ask_site(row[0] if row else user_id, password)
        if not user:
            return None
        if user.get("role") not in ("USER", "MANAGER", "ADMIN"):   # GUEST: 가입만 하고 승인받지 않음
            raise Refused("홈페이지에서 아직 정회원으로 승인되지 않았습니다. 관리자에게 문의하세요")
        student = (user.get("studentNumber") or "").strip()
        try:
            provision.check_user_id(student)
        except provision.InputError:
            raise Refused("홈페이지 내 정보의 학번이 비어 있거나 모양이 맞지 않습니다. 고친 뒤 다시 하세요") from None
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            links = db.execute("SELECT id, site_id FROM links WHERE id = ? OR site_id = ?",
                               (student, user["id"])).fetchall()
            if links and links != [(student, user["id"])]:
                db.execute("ROLLBACK")
                raise Refused("학번이 처음 로그인했을 때와 다르거나 다른 계정이 쓰는 학번입니다. 관리자에게 문의하세요")
            db.execute("INSERT OR REPLACE INTO links VALUES (?, ?, ?, ?, ?, ?)",
                       (student, user["id"], user["username"], user["nickname"], user["email"],
                        int(user["role"] == "ADMIN")))
            db.execute("COMMIT")
        return self.find(student)

    def find(self, user_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT id, name, email, admin FROM links WHERE id = ?", (user_id,)).fetchone()
        return row and Member(row[0], row[1], row[2], (self.site_admins and bool(row[3])) or row[0] in self.admins)


def admin_list(text):
    """'2022078019, 2023001' 같은 글을 학번 목록으로. 모양이 틀린 학번이 있으면 서버가 켜지지 않는다."""
    return [part.strip() for part in text.replace(" ", ",").split(",") if part.strip()]


def site_admins_setting():
    """TUX_SITE_ADMINS: on(기본) = 홈페이지 ADMIN도 PVC 관리자, off = TUX_ADMINS 목록만. 그 밖의 값이면 서버가 켜지지 않는다."""
    value = os.environ.get("TUX_SITE_ADMINS", "on").strip().lower()
    if value not in ("on", "off"):
        raise ValueError("TUX_SITE_ADMINS는 on 또는 off여야 합니다")
    return value == "on"


def open_members():
    url = os.environ.get("TUX_SITE_URL")
    if not url:
        return SqliteMembers()
    return WebsiteMembers(url, admins=admin_list(os.environ.get("TUX_ADMINS", "")), site_admins=site_admins_setting())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="본인인증 확인과 시험용 회원 DB")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="홈페이지 로그인 API로 확인되는지 시험")
    p = commands.add_parser("add", help="시험용 회원 추가 또는 덮어쓰기")
    for option in ("--id", "--name", "--email"):
        p.add_argument(option, required=True)
    p.add_argument("--admin", action="store_true")
    args = parser.parse_args()
    if args.command == "check":
        site = WebsiteMembers(os.environ.get("TUX_SITE_URL", "https://tux.cbnu.ac.kr"), path=None)
        found = site.ask_site(input("홈페이지 아이디: ").strip(), getpass.getpass("비밀번호: "))
        if not found:
            raise SystemExit("아이디나 비밀번호가 맞지 않습니다")
        admins = admin_list(os.environ.get("TUX_ADMINS", ""))
        site_admin = site_admins_setting() and found['role'] == 'ADMIN'
        print(f"성공: 홈페이지 권한 {found['role']}, 학번 {'있음' if found.get('studentNumber') else '없음'}, "
              f"이메일 {'있음' if '@' in (found.get('email') or '') else '없음'}, "
              f"PVC 관리자 {'예' if site_admin or (found.get('studentNumber') or '').strip() in admins else '아니오'}")
        raise SystemExit
    secret = getpass.getpass("비밀번호: ")
    if len(secret) < 8 or secret != getpass.getpass("한 번 더: "):
        raise SystemExit("비밀번호가 8자보다 짧거나 서로 다릅니다")
    SqliteMembers().add(args.id, args.name, args.email, args.admin, secret)
    print("추가했습니다")
