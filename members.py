"""본인인증. 동아리 인원관리 DB가 정해지면 이 파일만 바꾼다.

server.py가 쓰는 것은 두 함수뿐이다.
  authenticate(user_id, password) → Member 또는 None
  find(user_id)                   → Member 또는 None  (요청마다 부른다. 탈퇴·권한 변경이 바로 반영된다)

지금은 시험용 SQLite다. 회원 추가: python members.py add --id test --name 홍길동 --email a@b.c [--admin]
"""
import argparse
import getpass
import hashlib
import os
import secrets
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass

import provision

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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="시험용 회원 DB")
    p = parser.add_subparsers(dest="command", required=True).add_parser("add", help="회원 추가 또는 덮어쓰기")
    for option in ("--id", "--name", "--email"):
        p.add_argument(option, required=True)
    p.add_argument("--admin", action="store_true")
    args = parser.parse_args()
    secret = getpass.getpass("비밀번호: ")
    if len(secret) < 8 or secret != getpass.getpass("한 번 더: "):
        raise SystemExit("비밀번호가 8자보다 짧거나 서로 다릅니다")
    SqliteMembers().add(args.id, args.name, args.email, args.admin, secret)
    print("추가했습니다")
