#!/usr/bin/env python3
"""main에서 도는 PVC 신청 서버. 화면은 없고 CLI(tuxpvc.py)가 부르는 JSON API만 있다.

환경 변수
  TUX_DB            신청 DB 파일 (기본 /data/requests.db)
  TUX_SITE_URL      동아리 홈페이지 주소. 예: https://tux.cbnu.ac.kr  (없으면 시험용 회원 DB를 쓴다)
  TUX_MEMBERS_DB    회원 연결 정보를 담는 파일 (기본 /data/members.db)
  TUX_ADMINS        홈페이지 ADMIN 말고도 PVC 관리자로 둘 학번, 쉼표로 구분. 예: 2022078019,2023001
  TUX_CAPACITY_GIB  사용자에게 나눠 줄 전체 용량 (기본 70)
  TUX_BASE_PATH     웹사이트 주소 뒤에 붙는 경로. 예: /pvc  (기본 없음)
  TUX_JUMP_ADDRESS  같은 공유기 안에서 쓰는 SSH 입구 (기본 192.168.1.201:30022)
  TUX_JUMP_INTERNAL 중계가 연결할 jump host (기본 jump-host.tux-dev.svc.cluster.local:22)
  TUX_PORT          기본 8000
  TUX_PUBLIC_URL    부원이 쓰는 바깥 주소. 설치 스크립트에 들어간다 (기본 https://tux.cbnu.ac.kr/pvc)
  TUX_SMTP_HOST, TUX_SMTP_PORT(587), TUX_SMTP_USER, TUX_SMTP_PASSWORD, TUX_MAIL_FROM

이메일 설정 확인: python server.py test-mail 받는주소

CLI 내려받기 (로그인 없이): {TUX_BASE_PATH}/install, /install-windows, /client
  curl -fsSL https://tux.cbnu.ac.kr/pvc/install | sh            (macOS, Linux, WSL)
  irm https://tux.cbnu.ac.kr/pvc/install-windows | iex          (Windows PowerShell)
주소에 확장자를 붙이지 않는다: 홈페이지 nginx의 ModSecurity가 .sh 같은 주소를 403으로 막는다.

SSH 중계 (HTTP 요청 방식, 기본): POST {TUX_BASE_PATH}/ssh/open 으로 열고, /ssh/<번호>/up 으로 보내고,
/ssh/<번호>/down 으로 받는다 (받을 것이 없으면 최대 15초 기다렸다 답한다). 모두 JSON + base64다.
학교 앞단 장비가 WebSocket의 Upgrade 헤더를 빼고, 홈페이지 웹 방화벽이 JSON 말고는 요청 본문을 막기 때문이다.

SSH 중계 (WebSocket 방식, 같은 학교망 안에서만): GET {TUX_BASE_PATH}/ssh 를 WebSocket으로 올리면, 로그인했고 사용 중인 환경이 있는 회원에 한해
jump host로 바이트를 그대로 넘긴다. 홈페이지 HTTPS(443)만 열리는 곳에서도 SSH로 접속할 수 있게 하는 길이다.
SSH 암호화는 부원 PC와 학생 환경 사이에서 끝나므로, 이 서버와 홈페이지 서버는 내용을 볼 수 없다.
"""
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import smtplib
import socket
import ssl
import struct
import sys
import threading
import time
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import provision
from members import open_members
from service import Refused, Service

log = logging.getLogger("tux-pvc")
MAX_BODY = 512 * 1024
RELAY_WAIT, RELAY_IDLE = 15, 90                 # down이 기다리는 최대 시간, 이만큼 요청이 없으면 중계를 닫는다
RELAY_UP_MAX, RELAY_DOWN_MAX = 256 * 1024, 256 * 1024   # 한 번에 오가는 양. 홈페이지 nginx가 /pvc/ssh/에서 웹 방화벽 검사를 끈다
RELAY_BUFFER = 4 * 1024 * 1024                 # 부원이 받아 가지 않은 데이터를 이만큼까지만 쌓는다


class Relay:
    """HTTP 요청 방식 SSH 중계 하나. jump host와의 연결을 잡고, 받은 것을 부원이 가져갈 때까지 쌓아 둔다."""

    def __init__(self, user_id, upstream):
        self.user_id, self.up = user_id, upstream
        self.buf, self.eof, self.closed = bytearray(), False, False
        self.cond, self.seen = threading.Condition(), time.monotonic()
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            while True:
                with self.cond:   # 부원이 가져가지 않으면 더 읽지 않는다 (jump host 쪽에서 기다리게 됨)
                    self.cond.wait_for(lambda: len(self.buf) < RELAY_BUFFER or self.closed)
                    if self.closed:
                        return
                data = self.up.recv(65536)
                if not data:
                    break
                with self.cond:
                    self.buf += data
                    self.cond.notify_all()
        except OSError:
            pass
        with self.cond:
            self.eof = True
            self.cond.notify_all()

    def send(self, data):
        self.seen = time.monotonic()
        self.up.sendall(data)

    def take(self, wait):
        """받은 것을 돌려준다. 없으면 wait초까지 기다린다. (내용, 끝났는가)"""
        self.seen = time.monotonic()
        with self.cond:
            self.cond.wait_for(lambda: self.buf or self.eof or self.closed, timeout=wait)
            data = bytes(self.buf[:RELAY_DOWN_MAX])
            del self.buf[:RELAY_DOWN_MAX]
            self.cond.notify_all()
            return data, (self.eof or self.closed) and not self.buf

    def half_close(self):
        try:
            self.up.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()
        try:
            self.up.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.up.close()
MAX_FAILS, LOCK_SECONDS = 5, 300   # 비밀번호를 5번 틀리면 5분 동안 그 학번의 로그인을 막는다
TUNNELS_PER_USER, TUNNELS_TOTAL = 4, 64   # 동시에 열 수 있는 SSH 중계 수
PING_SECONDS, IDLE_SECONDS = 30, 120      # 30초마다 ping, 120초 동안 아무것도 안 오면 끊는다
MAX_FRAME = 1 << 20
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"   # RFC 6455가 정한 값


def ws_xor(data, key):
    """WebSocket 마스크를 씌우거나 벗긴다 (같은 계산)."""
    if not data:
        return data
    pad = (key * (len(data) // 4 + 1))[:len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(len(data), "big")


def ws_frame(opcode, payload, mask):
    """WebSocket 프레임 하나. 서버가 보내는 것은 마스크 없음, 클라이언트가 보내는 것은 마스크 있음."""
    size, bit = len(payload), 0x80 if mask else 0
    head = bytes([0x80 | opcode])
    if size < 126:
        head += bytes([bit | size])
    elif size < 65536:
        head += bytes([bit | 126]) + struct.pack("!H", size)
    else:
        head += bytes([bit | 127]) + struct.pack("!Q", size)
    if not mask:
        return head + payload
    key = os.urandom(4)
    return head + key + ws_xor(payload, key)


def ws_read(reader, masked):
    """프레임 하나를 읽어 (opcode, 내용)을 돌려준다. 연결이 끊겼으면 EOFError."""
    def exact(n):
        data = reader.read(n)
        if len(data) != n:
            raise EOFError
        return data

    first, second = exact(2)
    size = second & 0x7F
    if size == 126:
        size = struct.unpack("!H", exact(2))[0]
    elif size == 127:
        size = struct.unpack("!Q", exact(8))[0]
    if size > MAX_FRAME or bool(second & 0x80) != masked:
        raise ValueError("WebSocket 프레임의 모양이 맞지 않습니다")
    key = exact(4) if masked else None
    data = exact(size)
    return first & 0x0F, ws_xor(data, key) if key else data


HERE = Path(__file__).resolve().parent
# 주소 → (파일, 형식). 로그인 없이 받는다. 설치 스크립트의 __TUXPVC_URL__ 자리에 바깥 주소를 넣는다.
# 형식에 text/plain을 쓰지 않는다: 홈페이지 nginx의 ModSecurity가 text/plain·text/html·text/xml 응답의 내용을 검사하며
# 16KB 근처에서 자르거나 쉘 스크립트를 502로 막는다. 아래 형식은 검사 대상이 아니고, charset으로 한글도 그대로 읽힌다.
DOWNLOADS = {
    "/client": ("tuxpvc.py", "text/x-python; charset=utf-8"),
    "/install": ("install.sh", "text/x-shellscript; charset=utf-8"),
    "/install-windows": ("install.ps1", "text/x-powershell; charset=utf-8"),
}


class Download(bytes):
    """JSON이 아니라 파일 그대로 보내는 응답."""
    def __new__(cls, data, kind):
        self = super().__new__(cls, data)
        self.kind = kind
        return self


def download(path, public_url):
    name, kind = DOWNLOADS[path]
    try:
        text = (HERE / name).read_text(encoding="utf-8")
    except OSError:
        raise HttpError(404, "없는 주소입니다") from None
    return Download(text.replace("__TUXPVC_URL__", public_url).encode(), kind)


class HttpError(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status = status


def send_mail(address, subject, body):
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = os.environ["TUX_MAIL_FROM"], address, subject
    message.set_content(body)
    with smtplib.SMTP(os.environ["TUX_SMTP_HOST"], int(os.environ.get("TUX_SMTP_PORT", "587")), timeout=20) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        if os.environ.get("TUX_SMTP_USER"):
            smtp.login(os.environ["TUX_SMTP_USER"], os.environ["TUX_SMTP_PASSWORD"])
        smtp.send_message(message)


class App:
    """요청을 알맞은 함수로 보낸다. 회원 확인과 관리자 확인은 모두 여기서 한다."""

    def __init__(self, service, members, base_path="", wake=lambda: None,
                 jump=("jump-host.tux-dev.svc.cluster.local", 22), public_url="https://tux.cbnu.ac.kr/pvc"):
        self.service, self.members, self.wake, self.jump = service, members, wake, jump
        self.public_url = public_url.rstrip("/")
        self.base = base_path.rstrip("/")
        self.fails, self.tunnels, self.lock = {}, {}, threading.Lock()
        self.relays = {}
        threading.Thread(target=self.reap, daemon=True).start()

    def reap(self):
        """요청이 끊긴 HTTP 중계를 닫는다 (부원 PC가 꺼지거나 네트워크가 끊긴 경우)."""
        while True:
            time.sleep(10)
            now = time.monotonic()
            for relay_id, relay in list(self.relays.items()):
                if now - relay.seen > RELAY_IDLE:
                    self.end_relay(relay_id)

    def claim(self, member):
        """중계를 하나 더 열어도 되는지 확인하고 센다. 끝나면 close_tunnel."""
        if not self.service.has_active(member.id):
            raise HttpError(403, "사용 중인 환경이 없습니다. 승인되어 '사용 중'이 된 뒤에 접속하세요")
        with self.lock:
            if sum(self.tunnels.values()) >= TUNNELS_TOTAL or self.tunnels.get(member.id, 0) >= TUNNELS_PER_USER:
                raise HttpError(429, "동시에 열 수 있는 접속 수를 넘었습니다. 쓰지 않는 창을 닫으세요")
            self.tunnels[member.id] = self.tunnels.get(member.id, 0) + 1

    def open_relay(self, member):
        self.claim(member)
        try:
            upstream = socket.create_connection(self.jump, timeout=10)
        except OSError:
            self.close_tunnel(member.id)
            log.warning("jump host %s:%s에 연결하지 못함", *self.jump)
            raise HttpError(503, "jump host에 연결할 수 없습니다. 관리자에게 알려 주세요") from None
        upstream.settimeout(None)
        relay_id = secrets.token_urlsafe(24)
        self.relays[relay_id] = Relay(member.id, upstream)
        log.info("SSH 중계 시작 (HTTP): %s", member.id)
        return {"id": relay_id}

    def end_relay(self, relay_id):
        relay = self.relays.pop(relay_id, None)
        if relay:
            relay.close()
            self.close_tunnel(relay.user_id)
            log.info("SSH 중계 끝 (HTTP): %s", relay.user_id)

    def use_relay(self, member, relay_id, action, data):
        relay = self.relays.get(relay_id)
        if not relay or relay.user_id != member.id:
            return {"data": "", "end": True}   # 이미 끝났거나 남의 중계: 끝난 것으로 알린다
        if action == "up":
            try:
                relay.send(base64.b64decode(text(data, "data", RELAY_UP_MAX * 2), validate=True))
            except OSError:
                self.end_relay(relay_id)
                return {"end": True}
            return {"end": False}
        if action == "eof":
            relay.half_close()
            return {"end": False}
        if action == "close":
            self.end_relay(relay_id)
            return {"end": True}
        chunk, end = relay.take(RELAY_WAIT)   # down
        if end:
            self.end_relay(relay_id)
        return {"data": base64.b64encode(chunk).decode(), "end": end}

    def local_path(self, path):
        """웹사이트에서 붙은 앞 경로(/pvc)를 뗀다."""
        if not self.base:
            return path
        if not path.startswith(self.base + "/"):
            raise HttpError(404, "없는 주소입니다")
        return path[len(self.base):]

    def open_tunnel(self, path, token):
        """SSH 중계를 열어도 되는지 확인하고 학번을 돌려준다. 다 쓰면 close_tunnel을 부른다."""
        if self.local_path(path) != "/ssh":
            raise HttpError(404, "없는 주소입니다")
        user_id = self.service.session_user(token) if token else None
        member = self.members.find(user_id) if user_id else None
        if not member:
            raise HttpError(401, "로그인이 필요합니다 (tuxpvc login)")
        self.claim(member)
        return member.id

    def close_tunnel(self, user_id):
        with self.lock:
            self.tunnels[user_id] -= 1
            if not self.tunnels[user_id]:
                del self.tunnels[user_id]

    def login(self, data):
        user_id, password = text(data, "id", 57), text(data, "password", 200)
        now = time.monotonic()
        with self.lock:
            self.fails = {k: v for k, v in self.fails.items() if v[1] > now}
            if self.fails.get(user_id, (0, 0))[0] >= MAX_FAILS:
                raise HttpError(429, "로그인에 여러 번 실패했습니다. 5분 뒤에 다시 하세요")
            # 확인하기 전에 먼저 센다: 동시에 많이 보내도 5번을 넘지 못한다
            self.fails[user_id] = (self.fails.get(user_id, (0, 0))[0] + 1, now + LOCK_SECONDS)
        member = self.members.authenticate(user_id, password)
        if not member:
            raise HttpError(401, "학번이나 비밀번호가 맞지 않습니다")
        with self.lock:
            self.fails.pop(user_id, None)
        return {"token": self.service.open_session(member.id), "name": member.name, "admin": member.admin}

    def handle(self, method, path, token, data):
        if path == "/healthz":   # 쿠버네티스가 Pod에 직접 묻는다. 앞 경로가 붙지 않는다
            return "ok"
        path = self.local_path(path)
        route = (method, path)
        if method == "GET" and path in DOWNLOADS:
            return download(path, self.public_url)
        if route == ("POST", "/login"):
            return self.login(data)

        user_id = self.service.session_user(token) if token else None
        member = self.members.find(user_id) if user_id else None
        if not member:
            raise HttpError(401, "로그인이 필요합니다 (tuxpvc login)")
        if route == ("POST", "/logout"):
            self.service.close_session(token)
            return {"message": "로그아웃했습니다"}
        if route == ("POST", "/ssh/open"):
            return self.open_relay(member)
        match = re.fullmatch(r"/ssh/([A-Za-z0-9_-]{32})/(up|down|eof|close)", path)
        if method == "POST" and match:
            return self.use_relay(member, match[1], match[2], data)
        if route == ("GET", "/options"):
            return self.service.options()
        if route == ("GET", "/requests"):
            return self.service.mine(member.id)
        if route == ("POST", "/requests"):
            storage = data.get("storage")
            if type(storage) is not int:
                raise HttpError(400, "storage는 정수여야 합니다")
            return self.service.request(member, text(data, "os", 50), text(data, "size", 50), storage,
                                        text(data, "public_key", 8000))
        if route == ("POST", "/cancel"):
            return self.service.cancel(member.id)
        if route == ("POST", "/extend"):
            return self.service.extend(member.id)

        if path.startswith("/admin/"):
            if not member.admin:
                raise HttpError(403, "관리자만 할 수 있습니다")
            if route in (("GET", "/admin/requests"), ("GET", "/admin/requests/all")):
                return self.service.listing(everything=path.endswith("/all"))
            match = re.fullmatch(r"/admin/requests/([0-9]{1,15})/(approve|reject|delete)", path)
            if method == "POST" and match:
                row_id = int(match[1])
                log.info("관리자 %s: %s %s번", member.id, match[2], row_id)
                if match[2] == "reject":
                    return self.service.reject(row_id, text(data, "reason", 300))
                if match[2] == "delete":
                    result = self.service.force_delete(row_id, text(data, "reason", 300))
                    self.wake()   # 다음 차례를 기다리지 않고 바로 지운다
                    return result
                result = self.service.approve(row_id)
                self.wake()   # 다음 차례를 기다리지 않고 바로 만든다
                return result
        raise HttpError(404, "없는 주소입니다")


def text(data, key, limit):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise HttpError(400, f"{key} 값이 없거나 너무 깁니다")
    return value


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        timeout = 20   # 느리게 보내며 연결을 붙잡는 요청을 끊는다

        def reply(self, status, result):
            body = json.dumps(result, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def token(self):
            header = self.headers.get("Authorization", "")
            return header.removeprefix("Bearer ") if header.startswith("Bearer ") else None

        def answer(self):
            try:
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 <= size <= MAX_BODY:
                    raise HttpError(413, "요청이 너무 큽니다")
                data = json.loads(self.rfile.read(size)) if size else {}
                if not isinstance(data, dict):
                    raise ValueError
                status, result = 200, app.handle(self.command, self.path.split("?")[0], self.token(), data)
            except HttpError as error:
                status, result = error.status, {"error": str(error)}
            except Refused as error:
                status, result = 409, {"error": str(error)}
            except provision.InputError as error:
                status, result = 400, {"error": str(error)}
            except (ValueError, RecursionError):
                status, result = 400, {"error": "요청의 모양이 맞지 않습니다"}
            except Exception:
                log.exception("요청 처리 실패")
                status, result = 503, {"error": "서버나 클러스터에 문제가 있습니다. 잠시 뒤 다시 하세요"}
            if isinstance(result, Download):
                return self.send_file(result)
            self.reply(status, result)

        def send_file(self, data):
            self.send_response(200)
            self.send_header("Content-Type", data.kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("Upgrade", "").lower() == "websocket":
                return self.tunnel()
            return self.answer()

        do_POST = answer

        def tunnel(self):
            """WebSocket으로 올린 연결과 jump host 사이에서 바이트를 그대로 주고받는다."""
            self.close_connection = True
            try:
                key = self.headers.get("Sec-WebSocket-Key", "")
                if self.headers.get("Sec-WebSocket-Version") != "13" or len(base64.b64decode(key, validate=True)) != 16:
                    raise HttpError(400, "WebSocket 요청의 모양이 맞지 않습니다")
                user_id = app.open_tunnel(self.path.split("?")[0], self.token())
            except HttpError as error:
                return self.reply(error.status, {"error": str(error)})
            except (ValueError, Refused):
                return self.reply(400, {"error": "WebSocket 요청의 모양이 맞지 않습니다"})
            except Exception:
                log.exception("SSH 중계 확인 실패")
                return self.reply(503, {"error": "서버에 문제가 있습니다. 잠시 뒤 다시 하세요"})
            try:
                try:
                    upstream = socket.create_connection(app.jump, timeout=10)
                except OSError:
                    log.warning("jump host %s:%s에 연결하지 못함", *app.jump)
                    return self.reply(503, {"error": "jump host에 연결할 수 없습니다. 관리자에게 알려 주세요"})
                accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
                self.send_response(101, "Switching Protocols")
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept)
                self.end_headers()
                log.info("SSH 중계 시작: %s", user_id)
                self.relay(upstream)
            finally:
                app.close_tunnel(user_id)
                log.info("SSH 중계 끝: %s", user_id)

        def relay(self, upstream):
            upstream.settimeout(None)
            self.connection.settimeout(IDLE_SECONDS)   # 클라이언트가 사라지면 ping 응답이 끊겨 여기서 끝난다
            lock, stop = threading.Lock(), threading.Event()

            def send(opcode, data=b""):
                with lock:
                    self.wfile.write(ws_frame(opcode, data, mask=False))

            def down():   # jump host → 부원 PC
                try:
                    while data := upstream.recv(65536):
                        send(2, data)
                    send(8)
                except OSError:
                    pass
                stop.set()
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            def ping():
                while not stop.wait(PING_SECONDS):
                    try:
                        send(9)
                    except OSError:
                        return

            threading.Thread(target=down, daemon=True).start()
            threading.Thread(target=ping, daemon=True).start()
            try:   # 부원 PC → jump host
                while not stop.is_set():
                    opcode, data = ws_read(self.rfile, masked=True)
                    if opcode in (0, 1, 2):
                        upstream.sendall(data)
                    elif opcode == 9:
                        send(10, data)
                    elif opcode == 8:   # 부원 쪽이 끝남: jump host에 '더 보낼 것 없음'만 알리고 남은 응답은 다 보낸다
                        try:
                            upstream.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        stop.wait(IDLE_SECONDS)
                        break
            except (EOFError, OSError, ValueError):
                pass
            finally:
                stop.set()
                try:
                    upstream.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                upstream.close()

        def log_message(self, form, *args):
            if self.path != "/healthz":
                log.info(form, *args)

    return Handler


def work(service, wake, mail_ready):
    while True:
        try:
            service.tick()
            if mail_ready:
                service.send_mails(send_mail)
        except Exception:
            log.exception("작업자 오류")
        wake.wait(20)
        wake.clear()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from cluster import Cluster
    service = Service(os.environ.get("TUX_DB", "/data/requests.db"), Cluster(),
                      int(os.environ.get("TUX_CAPACITY_GIB", "70")),
                      os.environ.get("TUX_JUMP_ADDRESS", "192.168.1.201:30022"))
    mail_ready = all(os.environ.get(key) for key in ("TUX_SMTP_HOST", "TUX_MAIL_FROM"))
    if not mail_ready:
        log.warning("TUX_SMTP_HOST, TUX_MAIL_FROM이 없어 이메일을 보내지 않고 쌓아 둡니다")
    wake = threading.Event()
    threading.Thread(target=work, args=(service, wake, mail_ready), daemon=True).start()
    host, _, port = os.environ.get("TUX_JUMP_INTERNAL", "jump-host.tux-dev.svc.cluster.local:22").rpartition(":")
    app = App(service, open_members(), os.environ.get("TUX_BASE_PATH", ""), wake.set, (host, int(port)),
              os.environ.get("TUX_PUBLIC_URL", "https://tux.cbnu.ac.kr/pvc"))
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("TUX_PORT", "8000"))), make_handler(app)).serve_forever()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "test-mail":
        send_mail(sys.argv[2], "[TUX Cloud] 시험 메일", "이 메일이 보이면 설정이 맞습니다.\n")
        print("보냈습니다")
    else:
        main()
