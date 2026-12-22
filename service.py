"""PVC 신청의 규칙과 보관 (SQLite). 시간·용량·상태 전환은 모두 여기서 정한다.

상태
  pending   월요일 자동 승인을 기다림
  waiting   용량이 모자라 예약됨. 다음 월요일에 pending보다 먼저 할당
  approved  승인됨, 만들 차례를 기다림
  creating  클러스터에 보내는 중
  binding   보냄. 볼륨이 붙고 SSH가 열리기를 기다림
  active    사용 중 (expires_at까지)
  deleting  만료되어 지우는 중. 다 지워질 때까지 용량을 차지한다
  expired / rejected / cancelled  끝난 신청

HTTP 요청은 DB의 상태만 바꾼다. 클러스터를 바꾸는 일은 tick()을 부르는 작업자 하나만 한다.
"""
import hashlib
import logging
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import provision

log = logging.getLogger("tux-pvc")
KST = timezone(timedelta(hours=9))
DAY = 24 * 3600
WEEK = 7 * DAY
RENEWAL_WEEKDAY, RENEWAL_HOUR = 0, 9   # 갱신일: 월요일(0) 09:00 한국 시간
SESSION_SECONDS = 12 * 3600

OPEN = ("pending", "waiting", "approved", "creating", "binding", "active", "deleting")   # 한 사람에 하나만
USING = ("approved", "creating", "binding", "active", "deleting")   # 용량을 차지하는 상태

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS volumes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, name TEXT NOT NULL, email TEXT NOT NULL,
    os TEXT NOT NULL, size TEXT NOT NULL, storage INTEGER NOT NULL, public_key TEXT NOT NULL,
    state TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL, expires_at INTEGER, reminded INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_per_user ON volumes(user_id) WHERE state IN {OPEN};
CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS mails (
    id INTEGER PRIMARY KEY, email TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
    tries INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0
);
"""


class Refused(Exception):
    """규칙에 맞지 않아 거절한 요청. 글을 사용자에게 그대로 보여 준다."""


def last_renewal(now):
    """now 이전(같은 때 포함)의 가장 가까운 갱신 시각."""
    day = datetime.fromtimestamp(now, KST).replace(hour=RENEWAL_HOUR, minute=0, second=0, microsecond=0)
    day -= timedelta(days=(day.weekday() - RENEWAL_WEEKDAY) % 7)
    stamp = int(day.timestamp())
    return stamp if stamp <= now else stamp - WEEK


def show_time(stamp):
    return datetime.fromtimestamp(stamp, KST).strftime("%Y-%m-%d %H:%M")


def marks(values):
    return ",".join("?" * len(values))


class Service:
    def __init__(self, db_path, cluster, capacity, jump_address, clock=time.time):
        self.db_path, self.cluster, self.capacity = db_path, cluster, capacity
        self.jump_address, self.clock = jump_address, clock
        conn = sqlite3.connect(db_path)
        conn.executescript(SCHEMA)
        conn.close()
        with self.tx() as db:   # 처음 켠 날 지난 갱신을 소급해 실행하지 않는다
            db.execute("INSERT OR IGNORE INTO meta VALUES ('last_renewal', ?)", (last_renewal(self.now()),))

    def now(self):
        return int(self.clock())

    @contextmanager
    def tx(self):
        """쓰기 잠금을 먼저 잡는 트랜잭션. 용량을 세고 바꾸는 사이에 다른 요청이 끼어들지 못한다."""
        conn = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # ---------- 도우미 ----------
    @staticmethod
    def total(db, states):
        return db.execute(f"SELECT COALESCE(SUM(storage), 0) FROM volumes WHERE state IN ({marks(states)})",
                          states).fetchone()[0]

    @staticmethod
    def move(db, row_id, old, new, **columns):
        """상태가 old일 때만 new로 바꾼다. 바뀌었으면 True."""
        columns = {"state": new, **columns}
        sets = ", ".join(f"{key} = ?" for key in columns)
        return db.execute(f"UPDATE volumes SET {sets} WHERE id = ? AND state = ?",
                          (*columns.values(), row_id, old)).rowcount == 1

    @staticmethod
    def mail(db, row, subject, body):
        db.execute("INSERT INTO mails (email, subject, body) VALUES (?, ?, ?)",
                   (row["email"], f"[TUX Cloud] {subject}", f"{row['name']}님,\n\n{body}\n"))

    def ssh(self, row):
        name = f"u-dev-{row['user_id']}"
        target = provision.destination(name).removesuffix(":22")
        return f"ssh -J jump@{self.jump_address} {provision.IMAGES[row['os']]['user']}@{target}"

    # ---------- 로그인 세션 ----------
    def open_session(self, user_id):
        token = secrets.token_urlsafe(32)
        with self.tx() as db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (self.now(),))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                       (hashlib.sha256(token.encode()).hexdigest(), user_id, self.now() + SESSION_SECONDS))
        return token

    def session_user(self, token):
        with self.tx() as db:
            row = db.execute("SELECT user_id FROM sessions WHERE token_hash = ? AND expires_at > ?",
                             (hashlib.sha256(token.encode()).hexdigest(), self.now())).fetchone()
        return row and row["user_id"]

    def close_session(self, token):
        with self.tx() as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (hashlib.sha256(token.encode()).hexdigest(),))

    # ---------- 사용자 ----------
    def options(self):
        with self.tx() as db:
            free = self.capacity - self.total(db, USING + ("pending",))
        return {"os": list(provision.IMAGES), "sizes": provision.SIZES, "storage": list(provision.STORAGE_GIB),
                "free": max(free, 0), "next_renewal": last_renewal(self.now()) + WEEK}

    def request(self, member, os_name, size, storage, public_key):
        values = provision.build_values(member.id, os_name, size, storage, public_key)   # 틀리면 InputError
        gib = int(str(storage).strip())
        if gib > self.capacity:
            raise Refused(f"전체 용량({self.capacity}GiB)보다 큰 신청입니다")
        with self.tx() as db:
            self._refuse_second(db, member.id)
        if self.cluster.exists(member.id):   # 이 프로그램이 만들지 않은 공간. 만료 때 지우면 안 되므로 받지 않는다
            raise Refused("이 학번의 환경이 이미 클러스터에 있습니다. 관리자에게 문의하세요")
        when = show_time(last_renewal(self.now()) + WEEK)
        with self.tx() as db:
            self._refuse_second(db, member.id)
            free = max(self.capacity - self.total(db, USING + ("pending",)), 0)
            state = "pending" if gib <= free else "waiting"
            row_id = db.execute(
                "INSERT INTO volumes (user_id, name, email, os, size, storage, public_key, state, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (member.id, member.name, member.email, os_name, size, gib, values["SSH_PUBLIC_KEY"], state,
                 self.now())).lastrowid
        if state == "pending":
            text = f"신청했습니다. {when}에 자동 승인됩니다. 관리자가 먼저 승인하거나 반려할 수 있습니다"
        else:
            text = (f"지금 남은 용량은 {free}GiB로, 신청한 {gib}GiB보다 적습니다. "
                    f"예약했으며 다음 갱신일({when})에 우선 할당합니다")
        return {"id": row_id, "state": state, "message": text}

    @staticmethod
    def _refuse_second(db, user_id):
        if db.execute(f"SELECT 1 FROM volumes WHERE user_id = ? AND state IN ({marks(OPEN)})",
                      (user_id, *OPEN)).fetchone():
            raise Refused("진행 중인 신청이나 사용 중인 볼륨이 이미 있습니다 (한 사람에 하나)")

    def mine(self, user_id):
        with self.tx() as db:
            rows = db.execute("SELECT * FROM volumes WHERE user_id = ? ORDER BY id DESC LIMIT 10",
                              (user_id,)).fetchall()
        return [self.public(row) for row in rows]

    def public(self, row):
        keys = ("id", "user_id", "name", "os", "size", "storage", "state", "message", "created_at", "expires_at")
        result = {key: row[key] for key in keys} | {"ssh": None, "login": None, "host": None}
        if row["state"] == "active":   # 접속에 필요한 것: 로그인 계정과 클러스터 안의 주소
            target = provision.destination(f"u-dev-{row['user_id']}").removesuffix(":22")
            result |= {"ssh": self.ssh(row), "login": provision.IMAGES[row["os"]]["user"], "host": target}
        return result

    def has_active(self, user_id):
        with self.tx() as db:
            return bool(db.execute("SELECT 1 FROM volumes WHERE user_id = ? AND state = 'active'",
                                   (user_id,)).fetchone())

    def cancel(self, user_id):
        with self.tx() as db:
            row = db.execute("SELECT id, state FROM volumes WHERE user_id = ? AND state IN ('pending', 'waiting')",
                             (user_id,)).fetchone()
            if not row:
                raise Refused("취소할 수 있는 신청이 없습니다 (승인 전에만 취소할 수 있습니다)")
            self.move(db, row["id"], row["state"], "cancelled")
        return {"message": f"신청 {row['id']}번을 취소했습니다"}

    def extend(self, user_id):
        now = self.now()
        with self.tx() as db:
            row = db.execute("SELECT * FROM volumes WHERE user_id = ? AND state = 'active' AND expires_at > ?",
                             (user_id, now)).fetchone()
            if not row:
                raise Refused("연장할 수 있는 볼륨이 없습니다")
            if row["expires_at"] - now > WEEK:   # 여러 번 눌러 몇 주치를 미리 잡지 못하게 한다
                raise Refused(f"이미 연장했습니다. 만료: {show_time(row['expires_at'])}")
            if db.execute("SELECT 1 FROM volumes WHERE state = 'waiting'").fetchone():
                raise Refused("용량을 기다리는 예약이 있어 연장할 수 없습니다. "
                              f"{show_time(row['expires_at'])} 전에 자료를 백업하세요")
            expires = row["expires_at"] + WEEK
            db.execute("UPDATE volumes SET expires_at = ?, reminded = 0 WHERE id = ?", (expires, row["id"]))
        return {"message": f"자료를 그대로 두고 연장했습니다. 새 만료: {show_time(expires)}"}

    # ---------- 관리자 ----------
    def listing(self, everything=False):
        where = "" if everything else f"WHERE state IN {OPEN}"
        with self.tx() as db:
            rows = db.execute(f"SELECT * FROM volumes {where} ORDER BY id DESC LIMIT 200").fetchall()
            used = self.total(db, USING)
        return {"capacity": self.capacity, "used": used, "items": [self.public(row) for row in rows]}

    def approve(self, row_id):
        with self.tx() as db:
            row = db.execute("SELECT * FROM volumes WHERE id = ?", (row_id,)).fetchone()
            if not row or row["state"] not in ("pending", "waiting"):
                raise Refused("승인할 수 있는 신청이 아닙니다")
            free = self.capacity - self.total(db, USING)
            if row["storage"] > free:
                raise Refused(f"남은 용량({max(free, 0)}GiB)이 신청({row['storage']}GiB)보다 적습니다")
            self.move(db, row_id, row["state"], "approved", message="", expires_at=None)
        return {"message": f"신청 {row_id}번을 승인했습니다. 곧 환경을 만듭니다"}

    def reject(self, row_id, reason):
        with self.tx() as db:
            row = db.execute("SELECT * FROM volumes WHERE id = ?", (row_id,)).fetchone()
            if not row or row["state"] not in ("pending", "waiting", "approved"):
                raise Refused("반려할 수 있는 신청이 아닙니다")
            self.move(db, row_id, row["state"], "rejected", message=reason)
            self.mail(db, row, "신청이 반려되었습니다", f"사유: {reason}")
        return {"message": f"신청 {row_id}번을 반려했습니다"}

    def force_delete(self, row_id, reason):
        """관리자의 강제 삭제. 만든 환경은 작업자가 정상 절차(키 줄 → 공간)로 지우고 '만료'로 바꾼다.

        아직 만들지 않은 승인 건은 바로 끝낸다. 끝나면 신청자는 곧바로 새로 신청할 수 있다.
        대기·예약 중인 신청은 지울 것이 없으므로 반려를 쓴다.
        """
        with self.tx() as db:
            row = db.execute("SELECT * FROM volumes WHERE id = ?", (row_id,)).fetchone()
            if not row or row["state"] not in ("approved", "creating", "binding", "active"):
                raise Refused("삭제할 수 있는 볼륨이 아닙니다 (대기·예약 중인 신청은 반려하세요)")
            note = f"관리자 삭제: {reason}"
            if row["state"] == "approved":   # 아직 클러스터에 아무것도 없다
                self.move(db, row_id, "approved", "rejected", message=note)
            else:   # creating이면 작업자의 생성이 끝난 뒤 바로 지워진다 (_create가 상태를 못 바꾸고 _delete가 지운다)
                self.move(db, row_id, row["state"], "deleting", message=note)
            self.mail(db, row, "관리자가 볼륨을 삭제했습니다",
                      f"사유: {reason}\n환경과 볼륨의 자료가 삭제되며 되살릴 수 없습니다.\n필요하면 새로 신청할 수 있습니다.")
        return {"message": f"신청 {row_id}번({row['user_id']})을 삭제합니다. 잠시 뒤 '만료'로 바뀝니다"}

    # ---------- 작업자 ----------
    def tick(self):
        """할 일을 한 번 훑는다. 여러 번 불러도, 도중에 꺼졌다 켜져도 안전하다."""
        self._expire()
        self._renew()
        for state, step in (("deleting", self._delete), ("creating", self._recover),
                            ("approved", self._create), ("binding", self._bind)):
            with self.tx() as db:
                rows = db.execute("SELECT * FROM volumes WHERE state = ? ORDER BY id", (state,)).fetchall()
            for row in rows:
                try:
                    step(row)
                except Exception as error:   # 한 신청의 문제로 나머지가 멈추지 않게 한다. 다음 번에 다시 한다
                    log.exception("신청 %s번 처리 실패 (%s)", row["id"], state)
                    with self.tx() as db:
                        db.execute("UPDATE volumes SET message = ? WHERE id = ?", (str(error)[:300], row["id"]))

    def _expire(self):
        now = self.now()
        with self.tx() as db:
            for row in db.execute("SELECT * FROM volumes WHERE state = 'active' AND expires_at <= ?",
                                  (now,)).fetchall():
                self.move(db, row["id"], "active", "deleting")
                self.mail(db, row, "사용 기간이 끝났습니다", "환경과 볼륨의 자료를 삭제합니다. 다시 쓰려면 새로 신청하세요.")
            for row in db.execute("SELECT * FROM volumes WHERE state = 'active' AND reminded = 0 AND expires_at <= ?",
                                  (now + DAY,)).fetchall():
                db.execute("UPDATE volumes SET reminded = 1 WHERE id = ?", (row["id"],))
                self.mail(db, row, "내일 만료됩니다",
                          f"만료: {show_time(row['expires_at'])}\n만료되면 자료가 모두 삭제되고 되살릴 수 없습니다.\n"
                          "더 쓰려면 그 전에 tuxpvc extend 로 연장하거나 자료를 백업하세요.")

    def _renew(self):
        """매주 월요일: waiting 먼저, 그다음 pending을 신청 순서대로 승인한다. 안 들어가면 waiting으로 둔다."""
        due = last_renewal(self.now())
        with self.tx() as db:
            if db.execute("SELECT value FROM meta WHERE key = 'last_renewal'").fetchone()[0] >= due:
                return
            # 지우는 중인 볼륨은 곧 비므로 자리로 센다. 실제 생성은 다 지워진 뒤에 한다 (_create)
            free = self.capacity - self.total(db, tuple(s for s in USING if s != "deleting"))
            for row in db.execute("SELECT * FROM volumes WHERE state IN ('waiting', 'pending')"
                                  " ORDER BY state = 'waiting' DESC, id").fetchall():
                if row["storage"] <= free:
                    free -= row["storage"]
                    self.move(db, row["id"], row["state"], "approved", message="", expires_at=due + WEEK)
                else:
                    text = f"용량이 모자라 다음 갱신일({show_time(due + WEEK)})에 우선 할당합니다"
                    self.move(db, row["id"], row["state"], "waiting", message=text)
                    self.mail(db, row, "이번 주에 할당하지 못했습니다", text)
            db.execute("UPDATE meta SET value = ? WHERE key = 'last_renewal'", (due,))

    def _delete(self, row):
        if self.cluster.delete(row["user_id"]):
            with self.tx() as db:
                keep = row["message"] if row["message"].startswith("관리자 삭제") else ""   # 삭제 사유는 남긴다
                self.move(db, row["id"], "deleting", "expired", message=keep)

    def _recover(self, row):
        """만드는 도중에 서버가 꺼졌던 신청. 사용자에게 알리기 전이므로 반쯤 만든 것을 지우고 다시 만든다."""
        if self.cluster.delete(row["user_id"]):
            with self.tx() as db:
                self.move(db, row["id"], "creating", "approved")

    def _create(self, row):
        if self.cluster.exists(row["user_id"]):
            raise RuntimeError("같은 학번의 공간이 아직 클러스터에 있어 기다립니다")
        with self.tx() as db:
            if self.total(db, tuple(s for s in USING if s != "approved")) + row["storage"] > self.capacity:
                return   # 만료된 볼륨이 다 지워지기를 기다린다
            if not self.move(db, row["id"], "approved", "creating"):
                return   # 그 사이 관리자가 반려함
        try:
            self.cluster.create(row)
        except provision.InputError as error:   # 노드에 CPU·메모리 자리가 없음 등: 다음 갱신일로 미룬다
            with self.tx() as db:
                self.move(db, row["id"], "creating", "waiting", message=str(error), expires_at=None)
                when = show_time(last_renewal(self.now()) + WEEK)
                self.mail(db, row, "지금은 만들 수 없습니다", f"{error}\n다음 갱신일({when})에 우선 할당합니다.")
        # 다른 오류는 creating으로 남는다. 다음 번에 _recover가 정리하고 다시 만든다
        else:
            with self.tx() as db:
                self.move(db, row["id"], "creating", "binding", message="")

    def _bind(self, row):
        ready, text = self.cluster.ready(row["user_id"])
        with self.tx() as db:
            if not ready:
                db.execute("UPDATE volumes SET message = ? WHERE id = ?", (text, row["id"]))
                return
            now = self.now()
            expires = row["expires_at"] if row["expires_at"] and row["expires_at"] > now else now + WEEK
            self.move(db, row["id"], "binding", "active", message="", expires_at=expires, reminded=0)
            self.mail(db, row, "볼륨이 준비되었습니다",
                      f"용량: {row['storage']}GiB\n만료: {show_time(expires)}\n"
                      f"접속 (어디서나): python tuxpvc.py ssh\n같은 공유기 안에서는: {self.ssh(row)}\n\n"
                      "더 쓰려면 만료 전에 tuxpvc extend 로 연장하세요. 만료되면 자료가 삭제됩니다.")

    def send_mails(self, send):
        """보낼 이메일을 보낸다. 실패하면 5분 뒤에 다시, 20번까지 해 본다."""
        with self.tx() as db:
            rows = db.execute("SELECT * FROM mails WHERE next_try <= ? AND tries < 20 ORDER BY id LIMIT 20",
                              (self.now(),)).fetchall()
        for row in rows:
            try:
                send(row["email"], row["subject"], row["body"])
            except Exception as error:
                log.warning("이메일 %s번 전송 실패: %s", row["id"], type(error).__name__)
                with self.tx() as db:
                    db.execute("UPDATE mails SET tries = tries + 1, next_try = ? WHERE id = ?",
                               (self.now() + 300, row["id"]))
            else:
                with self.tx() as db:
                    db.execute("DELETE FROM mails WHERE id = ?", (row["id"],))
