"""자체 확인. 실행: python test_service.py (클러스터 없이 돈다. 시간과 클러스터는 가짜, DB와 HTTP는 진짜)"""
import contextlib
import io
import json
import re
import tempfile
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import provision
import tuxpvc
from members import Member, SqliteMembers, WebsiteMembers
import server
from server import App, make_handler
from service import DAY, KST, WEEK, Refused, Service, last_renewal

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA me"
OS = "rocky-10"
TMP = Path(tempfile.mkdtemp())


def at(day, hour, minute=0):   # 2026년 12월. 21일과 28일이 월요일
    return int(datetime(2026, 12, day, hour, minute, tzinfo=KST).timestamp())


class FakeCluster:
    def __init__(self):
        self.spaces, self.slow_delete, self.error = {}, False, None

    def exists(self, user_id):
        return user_id in self.spaces

    def create(self, row):
        if self.error:
            error, self.error = self.error, None
            self.spaces[row["user_id"]] = row["storage"]   # 반쯤 만들고 실패
            if isinstance(error, provision.InputError):
                del self.spaces[row["user_id"]]
            raise error
        self.spaces[row["user_id"]] = row["storage"]

    def ready(self, user_id):
        return True, "준비됨"

    def delete(self, user_id):
        if user_id not in self.spaces:
            return True
        if not self.slow_delete:
            del self.spaces[user_id]
        return False


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


count = 0


def setup(now=at(18, 12), capacity=30):
    global count
    count += 1
    clock, cluster = Clock(now), FakeCluster()
    return Service(str(TMP / f"{count}.db"), cluster, capacity, "jump:30022", clock), cluster, clock


def ask(service, user_id, gib):
    return service.request(Member(user_id, user_id, f"{user_id}@x.y", False), OS, "nano", gib, KEY)


def refused(function, *args):
    try:
        function(*args)
    except (Refused, provision.InputError) as error:
        return str(error)
    raise AssertionError("거절되지 않음")


def state(service, user_id):
    return service.mine(user_id)[0]["state"]


def run(service, times=4):
    for _ in range(times):
        service.tick()


def subjects(service):
    sent = []
    service.send_mails(lambda address, subject, body: sent.append((address.split("@")[0], subject)))
    return sent


# 1. 갱신 시각: 월요일 09:00 정각부터 그 주로 센다
assert last_renewal(at(21, 8, 59)) == at(14, 9) and last_renewal(at(21, 9)) == at(21, 9)
assert last_renewal(at(27, 23)) == at(21, 9)

# 2. 금요일 신청 → 월요일 자동 승인 → 알림 → 하루 전 알림 → 다음 월요일 만료·삭제
s, c, t = setup()
assert ask(s, "a", 10)["state"] == "pending"
run(s)
assert state(s, "a") == "pending" and not c.spaces
t.now = at(21, 9)
run(s)
assert state(s, "a") == "active" and c.spaces == {"a": 10}
assert s.mine("a")[0]["expires_at"] == at(28, 9) and "jump:30022" in s.mine("a")[0]["ssh"]
assert [x[1] for x in subjects(s)] == ["[TUX Cloud] 볼륨이 준비되었습니다"]
t.now = at(27, 9)
run(s)
assert "내일 만료" in subjects(s)[0][1] and not subjects(s)
t.now = at(28, 9)
run(s)
assert state(s, "a") == "expired" and not c.spaces

# 3. 한 사람에 하나, 클러스터에 이미 있는 학번, 잘못된 입력은 거절
s, c, t = setup()
ask(s, "a", 10)
assert "이미" in refused(ask, s, "a", 1)
c.spaces["old"] = 1
assert "이미 클러스터에" in refused(ask, s, "old", 1)
refused(ask, s, "b", 0)
assert s.cancel("a") and ask(s, "a", 5)

# 4. 용량 부족 → 안내와 예약 → 예약이 있으면 연장 거절 → 다음 월요일에 예약이 먼저
s, c, t = setup()
ask(s, "a", 20)
ask(s, "b", 10)
t.now = at(21, 9)
run(s)
answer = ask(s, "c", 15)
assert answer["state"] == "waiting" and "0GiB" in answer["message"] and "2026-12-28" in answer["message"]
assert "연장할 수 없습니다" in refused(s.extend, "a")
assert "적습니다" in refused(s.approve, answer["id"])
t.now = at(28, 8, 59)
run(s)
c.slow_delete = True   # 옛 볼륨이 천천히 지워지는 동안에는 만들지 않는다
t.now = at(28, 9)
run(s)
assert state(s, "c") == "approved" and "c" not in c.spaces and state(s, "a") == "deleting"
c.slow_delete = False
run(s)
assert state(s, "c") == "active" and c.spaces == {"c": 15}

# 5. 예약(나중 신청)이 일반 대기(먼저 신청)보다 먼저
s, c, t = setup()
ask(s, "a", 20)
ask(s, "late", 20)
assert state(s, "late") == "waiting"
t.now = at(21, 9)
run(s)
assert state(s, "late") == "active" and state(s, "a") == "waiting"
assert ("a", "[TUX Cloud] 이번 주에 할당하지 못했습니다") in subjects(s)

# 6. 연장: 자료는 그대로, 만료만 일주일 뒤로. 두 번 이어서는 안 됨. 만료 뒤에는 안 됨
s, c, t = setup()
ask(s, "a", 10)
t.now = at(21, 9)
run(s)
t.now += DAY
s.extend("a")
assert s.mine("a")[0]["expires_at"] == at(28, 9) + WEEK and "이미 연장" in refused(s.extend, "a")
t.now = at(28, 9)
run(s)
assert state(s, "a") == "active" and c.spaces == {"a": 10}
t.now = at(28, 9) + WEEK
refused(s.extend, "a")
run(s)
assert state(s, "a") == "expired"

# 7. 관리자 즉시 승인·반려
s, c, t = setup()
first, second = ask(s, "a", 10)["id"], ask(s, "b", 10)["id"]
s.approve(first)
run(s)
assert state(s, "a") == "active" and s.mine("a")[0]["expires_at"] == t.now + WEEK
s.reject(second, "목적 불분명")
assert s.mine("b")[0]["message"] == "목적 불분명"
refused(s.approve, second)
refused(s.reject, first, "x")

# 7-1. 관리자 강제 삭제: 만든 볼륨은 정상 절차로 지우고 '만료'로. 신청자는 곧바로 새로 신청할 수 있다
s, c, t = setup()
used = ask(s, "a", 10)["id"]
s.approve(used)
run(s)
assert state(s, "a") == "active" and c.spaces == {"a": 10}
assert "이미" in refused(ask, s, "a", 5)                                  # 지우기 전에는 두 번째 신청 거절
s.force_delete(used, "용도 외 사용")
assert state(s, "a") == "deleting" and s.listing()["used"] == 10   # 다 지워질 때까지 용량을 차지한다
c.slow_delete = True
run(s)
assert state(s, "a") == "deleting"
c.slow_delete = False
run(s)
assert state(s, "a") == "expired" and not c.spaces and s.mine("a")[0]["message"] == "관리자 삭제: 용도 외 사용"
assert ("a", "[TUX Cloud] 관리자가 볼륨을 삭제했습니다") in subjects(s)
assert ask(s, "a", 5)["state"] == "pending"                             # 다시 신청할 수 있다
s.approve(s.mine("a")[0]["id"])
s.force_delete(s.mine("a")[0]["id"], "x")                                # 만들기 전 승인 건: 바로 끝
assert state(s, "a") == "rejected" and not c.spaces
assert "반려하세요" in refused(s.force_delete, ask(s, "a", 1)["id"], "x")   # 대기 중은 반려를 쓴다
refused(s.force_delete, 9999, "x")
s.cancel("a")
s.approve(ask(s, "a", 2)["id"])
c.error = RuntimeError("끊김")
s.tick()
assert state(s, "a") == "creating"
s.force_delete(s.mine("a")[0]["id"], "만드는 중 삭제")                    # 만드는 도중이어도 지운다
run(s)
assert state(s, "a") == "expired" and not c.spaces

# 8. 만들다 오류: 정리하고 다시 만든다. 노드 자리 부족: 다음 갱신일 예약
s, c, t = setup()
s.approve(ask(s, "a", 10)["id"])
c.error = RuntimeError("끊김")
s.tick()
assert state(s, "a") == "creating"
run(s)
assert state(s, "a") == "active"
s.approve(ask(s, "b", 10)["id"])
c.error = provision.InputError("자리 없음")
run(s)
assert state(s, "b") == "waiting"

# 9. 서버가 월요일에 꺼져 있었으면 켜진 뒤 한 번 실행한다
s, c, t = setup()
ask(s, "a", 10)
t.now = at(23, 15)
run(s)
assert state(s, "a") == "active" and s.mine("a")[0]["expires_at"] == at(28, 9)

# 10. 동시에 신청해도 용량을 넘겨 pending이 되지 않는다
s, c, t = setup(capacity=30)
threads = [threading.Thread(target=ask, args=(s, f"u{n}", 10)) for n in range(8)]
[x.start() for x in threads]
[x.join() for x in threads]
assert sorted(x["state"] for x in s.listing()["items"]) == ["pending"] * 3 + ["waiting"] * 5

# 11. 메일 실패는 남겨 두었다가 5분 뒤 다시
s, c, t = setup()
s.reject(ask(s, "a", 1)["id"], "x")


def broken(*args):
    raise OSError


s.send_mails(broken)
assert not subjects(s)
t.now += 301
assert len(subjects(s)) == 1

# 12. 진짜 HTTP로 CLI까지
s, c, t = setup()
members = SqliteMembers(str(TMP / "members.db"))
members.add("boss", "관리자", "b@x.y", True, "boss-password")
members.add("kim", "김", "k@x.y", False, "kim-password")
web = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(s, members, "/pvc")))
threading.Thread(target=web.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{web.server_port}/pvc"
tuxpvc.SESSION = TMP / "home" / "session.json"
(TMP / "key.pub").write_text(KEY)
(TMP / "key").write_text("-----BEGIN OPENSSH PRIVATE KEY-----")


def cli(*args, password=None):
    tuxpvc.getpass.getpass = lambda prompt: password
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            tuxpvc.main(list(args))
        except SystemExit as stop:
            out.write(str(stop.code))
    return out.getvalue()


def sign_in(user_id, password):
    return cli("login", "--url", url, "--id", user_id, password=password)


order = ["request", "--os", OS, "--size", "nano", "--storage", "10", "--yes", "--key-file"]
assert "https" in cli("login", "--url", "http://example.com", "--id", "a", password="x")
assert "맞지 않습니다" in sign_in("kim", "wrong")
assert "로그인했습니다" in sign_in("kim", "kim-password")
assert tuxpvc.SESSION.stat().st_mode & 0o077 == 0
assert "개인키" in cli(*order, str(TMP / "key"))
assert "자동 승인" in cli(*order, str(TMP / "key.pub"))
assert "승인 대기" in cli("status")
assert "관리자만" in cli("admin", "approve", "1") and "관리자만" in cli("admin", "list")
token = json.loads(tuxpvc.SESSION.read_text())
cli("logout")
assert "로그인이 필요" in cli("status")
tuxpvc.SESSION.write_text(json.dumps(token))
assert "로그인이 필요" in cli("status")   # 로그아웃한 토큰은 서버에서도 못 쓴다
assert "(관리자)" in sign_in("boss", "boss-password")
assert "kim" in cli("admin", "list") and "승인했습니다" in cli("admin", "approve", "1")
run(s)
assert "목록에 없는" in cli("admin", "delete", "999", "--reason", "x", "--yes")
sign_in("kim", "kim-password")
assert "같은 공유기 안에서: ssh -J" in cli("status") and "접속 (어디서나)" in cli("status") and "연장했습니다" in cli("extend")

# 13. 메뉴: 번호만으로 로그인, 신청, 용량, 관리자 승인까지
(TMP / "home" / ".ssh").mkdir()
(TMP / "home" / ".ssh" / "id_ed25519.pub").write_text(KEY)
tuxpvc.Path.home = classmethod(lambda cls: TMP / "home")
tuxpvc.DEFAULT_URL = url


def play(*answers, password=None):
    """answers를 차례로 입력한다. 다 쓰면 입력이 끝난 것으로 본다."""
    lines = iter(answers)

    def typed(prompt=""):
        print(prompt, end="")
        try:
            return next(lines)
        except StopIteration:
            raise EOFError from None

    tuxpvc.input = typed
    return cli(password=password)


members.add("lee", "이", "l@x.y", False, "lee-password")
cli("logout")
screen = play("1", "", "9")
assert "일주일 단위로" in screen and "[사용법]" in screen and "감사합니다" in screen
screen = play("2", "lee", "9", "1", "1", "99", "5", "1", "y", "", "3", "", "7", "n", "", "9", password="lee-password")
assert "먼저 로그인" in screen and "목록에 있는 번호" in screen and "사이의 정수" in screen
assert "자동 승인됩니다" in screen and "지금 신청할 수 있는 용량" in screen and "[관리자]" not in screen
assert state(s, "lee") == "pending"
assert "연장할 수 있는 볼륨이 없습니다" in play("6", "y", "", "9")   # 오류가 나도 메뉴로 돌아온다
t.now += DAY
assert "만료되었습니다" in play("4", "lee", "", "9", password="lee-password")
cli("logout")
screen = play("8", "boss", "", "9", "1", "", "10", "", "13", password="boss-password")
assert "[관리자] 즉시 승인" in screen and "승인했습니다" in screen and "처리할 신청이 없습니다" in screen
assert state(s, "lee") == "approved"
for _ in range(5):
    sign_in("kim", "wrong")
assert "5분" in sign_in("kim", "kim-password")
web.shutdown()

# 14. 홈페이지 로그인 API (TUX-website-back-2와 같은 모양의 가짜 홈페이지)
def person(number, username, student, role="USER"):
    return {"id": number, "username": username, "nickname": username, "role": role, "studentNumber": student,
            "email": f"{username}@x.y"}


site_users = {u["username"]: u for u in (
    person(1, "alice", "2023001"), person(2, "mallory", "2023002"), person(3, "guest", "2023003", "GUEST"),
    person(4, "chief", "2023004", "ADMIN"), person(5, "empty", None), person(6, "2023001", "2023006"))}


class Site(BaseHTTPRequestHandler):
    def reply(self, status, data=None, token=None):
        self.send_response(status)
        if token is not None:
            self.send_header("Set-Cookie", f"token={token}; Max-Age=604800; Path=/; HttpOnly")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        good = data["username"] in site_users and data["password"] == f"pw-{data['username']}"
        self.reply(200 if good else 400, token=f"t.{data['username']}" if good else "")

    def do_GET(self):
        self.reply(200, site_users[self.headers["Cookie"].removeprefix("token=t.")])

    def log_message(self, *args):
        pass


site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
threading.Thread(target=site.serve_forever, daemon=True).start()
w = WebsiteMembers(f"http://127.0.0.1:{site.server_port}", str(TMP / "links.db"), admins=["2023001"])
assert w.authenticate("alice", "wrong") is None and w.authenticate("nobody", "x") is None
assert w.find("2023001") is None                                    # 목록에 있어도 로그인 전에는 회원이 아님
assert w.authenticate("alice", "pw-alice") == Member("2023001", "alice", "alice@x.y", True) == w.find("2023001")
assert w.authenticate("2023001", "pw-alice").id == "2023001"   # 두 번째부터는 학번으로도
assert w.authenticate("2023001", "pw-2023001") is None         # 남의 학번을 아이디로 만든 계정은 통하지 않는다
assert w.authenticate("chief", "pw-chief").admin                   # 홈페이지 ADMIN은 언제나 PVC 관리자
plain = WebsiteMembers(w.url, w.path)                                # 목록 없이 다시 켠 서버
assert not plain.find("2023001").admin and plain.find("2023004").admin   # 목록에서 빼면 바로 일반 회원, ADMIN은 그대로
strict = WebsiteMembers(w.url, w.path, admins=["2023001"], site_admins=False)   # TUX_SITE_ADMINS=off
assert strict.find("2023001").admin and not strict.find("2023004").admin    # 목록만 관리자, 홈페이지 ADMIN은 아님
assert not strict.authenticate("chief", "pw-chief").admin                   # 다시 로그인해도 마찬가지
from members import site_admins_setting
import os
os.environ.pop("TUX_SITE_ADMINS", None)
assert site_admins_setting() is True                                # 기본값: 홈페이지 ADMIN도 관리자
for value, expect in (("on", True), ("OFF", False), (" off ", False)):
    os.environ["TUX_SITE_ADMINS"] = value
    assert site_admins_setting() is expect
os.environ["TUX_SITE_ADMINS"] = "no"
try:
    site_admins_setting()
    raise SystemExit("잘못된 TUX_SITE_ADMINS 값을 받아들임")
except ValueError:
    pass
del os.environ["TUX_SITE_ADMINS"]
from members import admin_list
assert admin_list(" 2022078019, 2023001 ,,2023002 2023003") == ["2022078019", "2023001", "2023002", "2023003"]
try:
    WebsiteMembers("https://x.y", None, admins=["Bad_ID"])
    raise SystemExit("모양이 틀린 관리자 학번을 받아들임")
except provision.InputError:
    pass
assert "정회원" in refused(w.authenticate, "guest", "pw-guest")
assert "학번이 비어" in refused(w.authenticate, "empty", "pw-empty")
site_users["mallory"]["studentNumber"] = "2023001"             # 내 정보에서 학번을 남의 것으로 고침
assert "다른 계정" in refused(w.authenticate, "mallory", "pw-mallory")
site_users["alice"]["studentNumber"] = "2023009"
assert "다르거나" in refused(w.authenticate, "alice", "pw-alice")
site.shutdown()
try:
    WebsiteMembers("http://example.com", None)
    raise SystemExit("http 주소를 받아들임")
except ValueError:
    pass

# 15. SSH 중계: HTTPS(여기서는 HTTP) 안의 WebSocket으로 jump host까지. jump host 대신 받은 것을 돌려주는 서버
import os
import socket
import socketserver
import time


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        while data := self.request.recv(65536):
            self.request.sendall(data)


echo = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo)
echo.daemon_threads = True
threading.Thread(target=echo.serve_forever, daemon=True).start()
server.PING_SECONDS = 0.2
relay_app = App(s, members, "/pvc", jump=("127.0.0.1", echo.server_address[1]))
web2 = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(relay_app))
web2.daemon_threads = True
threading.Thread(target=web2.serve_forever, daemon=True).start()
url2 = f"http://127.0.0.1:{web2.server_port}/pvc"
assert "로그인했습니다" in cli("login", "--url", url2, "--id", "kim", password="kim-password")
session = json.loads(tuxpvc.SESSION.read_text())


def through_tunnel(payload, wait=0.0, who=None):
    """pump에 payload를 넣고, 돌아온 것을 받는다. wait초 동안 연결을 열어 둔다 (ping이 오가는 동안)."""
    read_end, write_end = os.pipe()
    out = io.BytesIO()
    worker = threading.Thread(target=tuxpvc.pump, args=(who or session, os.fdopen(read_end, "rb"), out))
    worker.start()
    time.sleep(wait)
    os.write(write_end, payload)
    for _ in range(100):
        if len(out.getvalue()) >= len(payload):
            break
        time.sleep(0.02)
    os.close(write_end)
    worker.join(5)
    assert not worker.is_alive()
    return out.getvalue()


big = os.urandom(300_000)                      # 프레임 여러 개로 나뉘는 크기
assert through_tunnel(b"SSH-2.0-test\r\n") == b"SSH-2.0-test\r\n"
assert through_tunnel(big) == big
assert through_tunnel(b"after pings", wait=0.7) == b"after pings"   # ping/pong이 오간 뒤에도 그대로
for _ in range(50):
    if not relay_app.tunnels:
        break
    time.sleep(0.02)
assert relay_app.tunnels == {}                  # 끝나면 접속 수를 돌려놓는다


def tunnel_error(who):
    try:
        tuxpvc.open_tunnel(who)
    except SystemExit as stop:
        return stop
    raise AssertionError("열리면 안 되는 중계가 열림")


assert isinstance(tunnel_error({"url": url2}), tuxpvc.LoginNeeded)                  # 로그인 안 함
assert isinstance(tunnel_error({"url": url2, "token": "made-up"}), tuxpvc.LoginNeeded)
assert "없는 주소" in str(tunnel_error({"url": url2 + "/x", "token": session["token"]}).code)
cli("login", "--url", url2, "--id", "lee", password="lee-password")
assert "사용 중인 환경이 없습니다" in str(tunnel_error(json.loads(tuxpvc.SESSION.read_text())).code)  # 승인만 됨
held = [tuxpvc.open_tunnel(session) for _ in range(server.TUNNELS_PER_USER)]
assert "동시에 열 수 있는" in str(tunnel_error(session).code)
for sock, reader in held:
    reader.close()
    sock.close()


def drained():
    for _ in range(100):
        if not relay_app.tunnels:
            return True
        time.sleep(0.05)
    return False


assert drained()
dead = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(s, members, "/pvc", jump=("127.0.0.1", 1))))
threading.Thread(target=dead.serve_forever, daemon=True).start()
assert "jump host에 연결할 수 없습니다" in str(
    tunnel_error({"url": f"http://127.0.0.1:{dead.server_port}/pvc", "token": session["token"]}).code)
raw = socket.create_connection(("127.0.0.1", web2.server_port))  # 마스크 없는 프레임은 끊는다
raw.sendall(b"GET /pvc/ssh HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Key: AAAAAAAAAAAAAAAAAAAAAA==\r\nSec-WebSocket-Version: 13\r\n"
            b"Authorization: Bearer " + session["token"].encode() + b"\r\n\r\n")
raw.settimeout(3)
assert b" 101 " in raw.recv(4096)
raw.sendall(b"\x82\x03abc")
rest = b""
while chunk := raw.recv(4096):
    rest += chunk
assert rest in (b"", b"\x88\x00")
raw.close()
assert drained()

# 15-1. HTTP 요청 방식 중계 (기본): WebSocket을 막는 앞단 장비가 있어도 일반 JSON 요청만 쓴다
server.RELAY_WAIT = 1


def through_poll(payload, wait=0.0, who=None):
    read_end, write_end = os.pipe()
    out = io.BytesIO()
    worker = threading.Thread(target=tuxpvc.poll_pump, args=(who or session, os.fdopen(read_end, "rb"), out))
    worker.start()
    time.sleep(wait)
    os.write(write_end, payload)
    for _ in range(300):
        if len(out.getvalue()) >= len(payload):
            break
        time.sleep(0.02)
    os.close(write_end)
    worker.join(10)
    assert not worker.is_alive()
    return out.getvalue()


assert through_poll(b"SSH-2.0-test\r\n") == b"SSH-2.0-test\r\n"
assert through_poll(big) == big                                   # 32KB씩 여러 번
assert through_poll(b"after waits", wait=2.5) == b"after waits"     # 받는 쪽이 여러 번 기다린 뒤에도
assert drained() and not relay_app.relays                         # 끝나면 중계와 접속 수를 정리한다
poller = tuxpvc.Poller(session)
opened = [poller.post("/ssh/open", {})["id"] for _ in range(server.TUNNELS_PER_USER)]
try:
    poller.post("/ssh/open", {})
    raise AssertionError("접속 수 제한을 넘음")
except SystemExit as stop:
    assert "동시에 열 수 있는" in str(stop.code)
cli("login", "--url", url2, "--id", "lee", password="lee-password")
other = tuxpvc.Poller(json.loads(tuxpvc.SESSION.read_text()))
assert other.post(f"/ssh/{opened[0]}/down", {})["end"]             # 남의 중계 번호로는 아무것도 못 받음
assert opened[0] in relay_app.relays                              # 그리고 남의 중계를 닫지도 못함
for relay_id in opened:
    poller.post(f"/ssh/{relay_id}/close", {})
assert drained()
try:
    other.post("/ssh/open", {})
    raise AssertionError("사용 중인 환경 없이 열림")
except SystemExit as stop:
    assert "사용 중인 환경이 없습니다" in str(stop.code)
try:
    tuxpvc.Poller({"url": url2}).post("/ssh/open", {})
    raise AssertionError("로그인 없이 열림")
except tuxpvc.LoginNeeded:
    pass
tuxpvc.SESSION.write_text(json.dumps(session))

# 16. ssh 설정 파일
tuxpvc.SESSION.write_text(json.dumps(session))
printed = cli("ssh", "--print-config")
assert "HostName ssh.u-dev-kim.svc.cluster.local" in printed and "ProxyJump tux-jump" in printed
assert "proxy" in printed and "User rocky" in printed
assert re.search(r"HostKeyAlias tux-kim-\d+\n", printed)  # 환경(신청 번호)마다 서버 키를 따로 기억한다
made = tuxpvc.ssh_config({"host": "h", "login": "u", "user_id": "kim", "id": 7}, "~/k", "/usr/bin/ssh", Path("/a b%/cfg"))
assert '-F "/a b%%/cfg" -W %h:%p tux-jump' in made and "IdentitiesOnly yes" in made and "ProxyJump" not in made
web2.shutdown()
dead.shutdown()
echo.shutdown()

# 17. CLI 내려받기: 로그인 없이, 설치 스크립트에는 바깥 주소가 들어간다
import urllib.request
dl = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(s, members, "/pvc", public_url="https://club.example/pvc/")))
threading.Thread(target=dl.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{dl.server_port}/pvc"
got = urllib.request.urlopen(base + "/client")
assert not got.headers["Content-Type"].startswith(("text/plain", "text/html", "text/xml"))  # 웹 방화벽 응답 검사 대상이 아님
got = got.read()
assert got == Path(tuxpvc.__file__).read_bytes()
sh = urllib.request.urlopen(base + "/install").read().decode()
assert 'BASE="${TUXPVC_URL:-https://club.example/pvc}"' in sh and "__TUXPVC_URL__" not in sh
ps = urllib.request.urlopen(base + "/install-windows")
assert ps.headers["Content-Type"] == "text/x-powershell; charset=utf-8" and "https://club.example/pvc" in ps.read().decode()
try:
    urllib.request.urlopen(base + "/server.py")
    raise SystemExit("다른 파일이 내려받아짐")
except urllib.error.HTTPError as error:
    assert error.code == 401   # 목록에 없는 주소는 일반 API처럼 로그인을 요구할 뿐, 파일을 주지 않는다
dl.shutdown()

# 18. 관리자 강제 삭제를 HTTP와 CLI로: 일반 회원은 못 하고, 학번을 틀리게 입력하면 취소
web3 = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(s, members, "/pvc")))
threading.Thread(target=web3.serve_forever, daemon=True).start()
url3 = f"http://127.0.0.1:{web3.server_port}/pvc"
kim_row = next(x for x in s.mine("kim") if x["state"] == "active")["id"]
cli("login", "--url", url3, "--id", "kim", password="kim-password")
assert "관리자만" in cli("admin", "delete", str(kim_row), "--reason", "x", "--yes")
cli("login", "--url", url3, "--id", "boss", password="boss-password")
tuxpvc.input = lambda prompt="": "wrong"
assert "취소했습니다" in cli("admin", "delete", str(kim_row), "--reason", "규칙 위반")
assert state(s, "kim") == "active"
tuxpvc.input = lambda prompt="": "kim"
assert "삭제합니다" in cli("admin", "delete", str(kim_row), "--reason", "규칙 위반")
run(s)
assert state(s, "kim") == "expired" and "kim" not in c.spaces
web3.shutdown()

print("모든 확인 통과")
