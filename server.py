#!/usr/bin/env python3
"""main에서 도는 PVC 신청 서버. 화면은 없고 CLI(tuxpvc.py)가 부르는 JSON API만 있다.

환경 변수
  TUX_DB            신청 DB 파일 (기본 /data/requests.db)
  TUX_SITE_URL      동아리 홈페이지 주소. 예: https://tux.cbnu.ac.kr  (없으면 시험용 회원 DB를 쓴다)
  TUX_MEMBERS_DB    회원 연결 정보를 담는 파일 (기본 /data/members.db)
  TUX_CAPACITY_GIB  사용자에게 나눠 줄 전체 용량 (기본 70)
  TUX_BASE_PATH     웹사이트 주소 뒤에 붙는 경로. 예: /pvc  (기본 없음)
  TUX_JUMP_ADDRESS  SSH 입구 (기본 192.168.1.201:30022)
  TUX_PORT          기본 8000
  TUX_SMTP_HOST, TUX_SMTP_PORT(587), TUX_SMTP_USER, TUX_SMTP_PASSWORD, TUX_MAIL_FROM

이메일 설정 확인: python server.py test-mail 받는주소
"""
import json
import logging
import os
import re
import smtplib
import ssl
import sys
import threading
import time
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import provision
from members import open_members
from service import Refused, Service

log = logging.getLogger("tux-pvc")
MAX_BODY = 16 * 1024
MAX_FAILS, LOCK_SECONDS = 5, 300   # 비밀번호를 5번 틀리면 5분 동안 그 학번의 로그인을 막는다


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

    def __init__(self, service, members, base_path="", wake=lambda: None):
        self.service, self.members, self.wake = service, members, wake
        self.base = base_path.rstrip("/")
        self.fails, self.lock = {}, threading.Lock()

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
        if self.base:
            if not path.startswith(self.base + "/"):
                raise HttpError(404, "없는 주소입니다")
            path = path[len(self.base):]
        route = (method, path)
        if route == ("POST", "/login"):
            return self.login(data)

        user_id = self.service.session_user(token) if token else None
        member = self.members.find(user_id) if user_id else None
        if not member:
            raise HttpError(401, "로그인이 필요합니다 (tuxpvc login)")
        if route == ("POST", "/logout"):
            self.service.close_session(token)
            return {"message": "로그아웃했습니다"}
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
            match = re.fullmatch(r"/admin/requests/([0-9]{1,15})/(approve|reject)", path)
            if method == "POST" and match:
                row_id = int(match[1])
                log.info("관리자 %s: %s %s번", member.id, match[2], row_id)
                if match[2] == "reject":
                    return self.service.reject(row_id, text(data, "reason", 300))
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

        def answer(self):
            try:
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 <= size <= MAX_BODY:
                    raise HttpError(413, "요청이 너무 큽니다")
                data = json.loads(self.rfile.read(size)) if size else {}
                if not isinstance(data, dict):
                    raise ValueError
                header = self.headers.get("Authorization", "")
                token = header.removeprefix("Bearer ") if header.startswith("Bearer ") else None
                status, result = 200, app.handle(self.command, self.path.split("?")[0], token, data)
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
            body = json.dumps(result, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer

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
    app = App(service, open_members(), os.environ.get("TUX_BASE_PATH", ""), wake.set)
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("TUX_PORT", "8000"))), make_handler(app)).serve_forever()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "test-mail":
        send_mail(sys.argv[2], "[TUX Cloud] 시험 메일", "이 메일이 보이면 설정이 맞습니다.\n")
        print("보냈습니다")
    else:
        main()
