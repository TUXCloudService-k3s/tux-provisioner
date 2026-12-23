#!/usr/bin/env python3
"""TUX Cloud PVC 신청 CLI. 사용자 PC에서 돈다. Python 3.10 이상만 있으면 되고 설치할 라이브러리가 없다.

python tuxpvc.py 만 실행하면 메뉴가 나온다. 아래 명령을 바로 쓸 수도 있다.
사용자: login, request, status, ssh, extend, cancel, logout
관리자: admin list [--all], admin approve 번호, admin reject 번호 --reason "사유",
        admin delete 번호 --reason "사유" (만든 볼륨을 강제로 지움)
"""
import argparse
import base64
import getpass
import hashlib
import http.client
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_URL = os.environ.get("TUXPVC_URL", "https://tux.cbnu.ac.kr/pvc")
SESSION = Path.home() / ".config" / "tuxpvc" / "session.json"
SSH_CONFIG = SESSION.parent / "ssh_config"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 1 << 20
KST = timezone(timedelta(hours=9))
STATES = {"pending": "승인 대기", "waiting": "용량 예약", "approved": "승인됨", "creating": "만드는 중",
          "binding": "준비 중", "active": "사용 중", "deleting": "삭제 중", "expired": "만료", "rejected": "반려",
          "cancelled": "취소"}


class LoginNeeded(SystemExit):
    """로그인하지 않았거나 로그인이 만료됨. 메뉴에서는 다시 로그인하게 한다."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):   # 로그인 정보를 다른 주소로 다시 보내지 않는다
        return None


def check_url(url, allow_http):
    parts = urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme not in ("https", "http") or not parts.hostname:
        sys.exit("서버 주소가 필요합니다. 예: tuxpvc login --url https://동아리주소/pvc")
    if parts.scheme == "http" and not (local or allow_http):
        sys.exit("http 주소로는 비밀번호가 그대로 노출됩니다. https 주소를 쓰세요 (시험할 때만 --allow-http)")
    return url.rstrip("/")


def call(session, method, path, data=None):
    headers = {"Content-Type": "application/json"}
    if session.get("token"):
        headers["Authorization"] = f"Bearer {session['token']}"
    body = json.dumps(data or {}).encode() if method == "POST" else None
    request = urllib.request.Request(session["url"] + path, body, headers, method=method)
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            reason = json.load(error)["error"]
        except (ValueError, KeyError, TypeError):
            reason = f"서버가 {error.code}로 답했습니다. 주소를 확인하세요"
        if error.code == 401 and session.get("token"):
            raise LoginNeeded("로그인이 필요합니다 (오래되어 만료되었을 수 있습니다): tuxpvc login")
        sys.exit(f"오류: {reason}")
    except ValueError:
        sys.exit("오류: 서버의 답을 읽을 수 없습니다. 주소를 확인하세요")
    except OSError as error:
        sys.exit(f"오류: 서버에 연결할 수 없습니다 ({getattr(error, 'reason', error)})")


def load_session():
    try:
        return json.loads(SESSION.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise LoginNeeded("로그인이 필요합니다: tuxpvc login")


def when(stamp):
    return datetime.fromtimestamp(stamp, KST).strftime("%Y-%m-%d %H:%M") if stamp else "-"


def choose(question, items):
    print(question)
    for number, (_, label) in enumerate(items, 1):
        print(f"  {number}) {label}")
    while True:
        answer = input("번호: ").strip()
        if answer in {str(n) for n in range(1, len(items) + 1)}:
            return items[int(answer) - 1][0]
        print("  목록에 있는 번호를 입력하세요")


def login(args):
    url = check_url(args.url or DEFAULT_URL or input("서버 주소: ").strip(), args.allow_http)
    user_id = args.id or input("홈페이지 아이디 (한 번 로그인한 뒤에는 학번도 됩니다): ").strip()
    session = {"url": url, "allow_http": args.allow_http}
    result = call(session, "POST", "/login", {"id": user_id, "password": getpass.getpass("비밀번호: ")})
    session.update(token=result["token"], name=result["name"], admin=result["admin"])
    SESSION.parent.mkdir(parents=True, exist_ok=True)
    SESSION.unlink(missing_ok=True)
    with os.fdopen(os.open(SESSION, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        json.dump(session, file)   # 본인만 읽을 수 있는 파일. 비밀번호는 저장하지 않는다
    print(f"{result['name']}님, 로그인했습니다" + (" (관리자)" if result["admin"] else ""))


def logout(args):
    session = load_session()
    SESSION.unlink(missing_ok=True)
    print(call(session, "POST", "/logout")["message"])


def ask(question, problem, default=None):
    """한 줄을 묻는다. problem(답)이 글을 돌려주면 그 이유를 보여 주고 다시 묻는다."""
    while True:
        answer = input(f"{question}{f' [{default}]' if default else ''}: ").strip() or default or ""
        reason = problem(answer)
        if not reason:
            return answer
        print(f"  {reason}")


def storage_problem(answer, low, high):
    if not (answer.isascii() and answer.isdigit() and len(answer) < 6 and low <= int(answer) <= high):
        return f"{low}~{high} 사이의 정수로 입력하세요"


def key_problem(answer):
    try:
        key = Path(answer).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, RuntimeError):
        return "공개키 파일을 읽을 수 없습니다"
    if "PRIVATE KEY" in key:
        return "개인키 파일입니다. 이름이 .pub으로 끝나는 공개키를 고르세요"


def ask_key():
    """PC에 있는 공개키를 찾아 번호로 고르게 한다."""
    found = sorted((Path.home() / ".ssh").glob("*.pub"))
    if found:
        chosen = choose("SSH 공개키", [(str(path), str(path)) for path in found] + [(None, "직접 입력")])
        if chosen:
            return chosen
    else:
        print("SSH 공개키를 찾지 못했습니다. 없다면 다른 터미널에서 ssh-keygen -t ed25519 로 만드세요")
    return ask("공개키 파일 경로 (.pub)", key_problem)


def request(args):
    session = load_session()
    options = call(session, "GET", "/options")
    low, high = options["storage"]
    show_capacity(options)
    os_name = args.os or choose("\nOS", [(name, name) for name in options["os"]])
    size = args.size or choose("\n크기", [(name, f"{name}  (CPU {s['cpu']} / 메모리 {s['memory']})")
                                        for name, s in options["sizes"].items()])
    storage = args.storage or ask(f"\nPVC 용량 GiB ({low}~{high})", lambda x: storage_problem(x, low, high))
    key_file = args.key_file or ask_key()
    problem = storage_problem(storage, low, high) or key_problem(key_file)   # 옵션으로 받은 값도 확인한다
    if problem:
        sys.exit(f"{problem}. 신청하지 않았습니다")
    print(f"\n[신청 내용]\n  OS    {os_name}\n  크기  {size}\n  용량  {storage}GiB\n  키    {key_file}")
    if int(storage) > options["free"]:
        print(f"  남은 용량보다 커서 예약되고, {when(options['next_renewal'])}에 우선 할당됩니다")
    if not args.yes and not yes("이대로 신청할까요?"):
        print("신청하지 않았습니다")
        return
    key = Path(key_file).expanduser().read_text(encoding="utf-8")
    result = call(session, "POST", "/requests",
                  {"os": os_name, "size": size, "storage": int(storage), "public_key": key})
    print(f"신청 {result['id']}번: {result['message']}")


def yes(question):
    return input(f"{question} (y/N): ").strip().lower() in ("y", "yes")


def show_capacity(options):
    print(f"지금 신청할 수 있는 용량: {options['free']}GiB")
    print(f"다음 갱신일(자동 승인): {when(options['next_renewal'])}")


def capacity(args):
    show_capacity(call(load_session(), "GET", "/options"))


# ---------- SSH 중계 (홈페이지 HTTPS 안으로 SSH를 실어 보낸다) ----------
def ws_xor(data, key):
    if not data:
        return data
    pad = (key * (len(data) // 4 + 1))[:len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(len(data), "big")


def ws_frame(opcode, payload):
    """클라이언트가 보내는 WebSocket 프레임 (규칙상 항상 마스크를 씌운다)."""
    size = len(payload)
    head = bytes([0x80 | opcode])
    if size < 126:
        head += bytes([0x80 | size])
    elif size < 65536:
        head += bytes([0x80 | 126]) + struct.pack("!H", size)
    else:
        head += bytes([0x80 | 127]) + struct.pack("!Q", size)
    key = os.urandom(4)
    return head + key + ws_xor(payload, key)


def ws_read(reader):
    """서버가 보낸 프레임 하나 (마스크 없음)를 (opcode, 내용)으로 읽는다."""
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
    if size > MAX_FRAME or second & 0x80:
        raise ValueError
    return first & 0x0F, exact(size)


def open_tunnel(session):
    """서버의 /ssh를 WebSocket으로 연다. (소켓, 읽기용 파일)을 돌려준다."""
    parts = urlsplit(session["url"])
    secure = parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    try:
        sock = socket.create_connection((parts.hostname, port), timeout=20)
        if secure:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=parts.hostname)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET {parts.path.rstrip('/')}/ssh HTTP/1.1\r\nHost: {parts.netloc}\r\n"
                      "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                      f"Authorization: Bearer {session.get('token', '')}\r\nUser-Agent: tuxpvc\r\n\r\n").encode())
        reader = sock.makefile("rb")
        status_line = reader.readline(1024).decode("latin-1").split()
        headers = {}
        for _ in range(100):
            line = reader.readline(8192).decode("latin-1").strip()
            if not line:
                break
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        code = int(status_line[1]) if len(status_line) > 1 and status_line[1].isdigit() else 0
        if code != 101:
            size = int(headers.get("content-length", "0") or 0)
            try:
                reason = json.loads(reader.read(min(size, 16384)))["error"]
            except (ValueError, KeyError, TypeError):
                reason = f"서버가 {code}로 답했습니다"
            sock.close()
            if code == 401:
                raise LoginNeeded(f"{reason}. 먼저 python tuxpvc.py login 을 실행하세요")
            sys.exit(f"오류: {reason}")
        expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        if headers.get("sec-websocket-accept") != expected:
            sock.close()
            sys.exit("오류: 서버의 응답이 WebSocket이 아닙니다. 홈페이지의 /pvc/ssh 설정을 확인하세요")
    except OSError as error:
        sys.exit(f"오류: 서버에 연결할 수 없습니다 ({error})")
    sock.settimeout(None)
    return sock, reader


def pump(session, inp, out):
    """inp에서 읽은 것을 서버로, 서버에서 온 것을 out으로 보낸다. 어느 한쪽이 끝나면 끝난다."""
    sock, reader = open_tunnel(session)
    lock = threading.Lock()

    def send(opcode, data=b""):
        with lock:
            sock.sendall(ws_frame(opcode, data))

    def upload():
        read = getattr(inp, "read1", inp.read)
        try:
            while data := read(65536):
                send(2, data)
            send(8)
        except (OSError, ValueError):
            pass

    threading.Thread(target=upload, daemon=True).start()
    try:
        while True:
            opcode, data = ws_read(reader)
            if opcode in (0, 1, 2):
                out.write(data)
                out.flush()
            elif opcode == 9:
                send(10, data)
            elif opcode == 8:
                break
    except (EOFError, OSError, ValueError):
        pass
    finally:
        reader.close()   # makefile로 만든 파일까지 닫아야 연결이 실제로 끊긴다
        sock.close()


class Poller:
    """HTTP 요청 방식 중계의 연결 하나. 같은 HTTPS 연결을 계속 쓴다 (매번 새로 열지 않는다)."""

    def __init__(self, session):
        parts = urlsplit(session["url"])
        self.host, self.secure = parts.hostname, parts.scheme == "https"
        self.port = parts.port or (443 if self.secure else 80)
        self.base, self.token, self.conn = parts.path.rstrip("/"), session.get("token", ""), None

    def post(self, path, data):
        body = json.dumps(data).encode()
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.token}", "User-Agent": "tuxpvc"}
        for attempt in (1, 2):   # 끊긴 연결을 다시 쓰려다 실패하면 한 번만 새로 연다
            try:
                if self.conn is None:
                    self.conn = (http.client.HTTPSConnection(self.host, self.port, timeout=60,
                                                             context=ssl.create_default_context())
                                 if self.secure else http.client.HTTPConnection(self.host, self.port, timeout=60))
                self.conn.request("POST", self.base + path, body, headers)
                response = self.conn.getresponse()
                raw = response.read()
                break
            except (OSError, http.client.HTTPException):
                if self.conn:
                    self.conn.close()
                self.conn = None
                if attempt == 2:
                    raise
        try:
            result = json.loads(raw)
        except ValueError:
            sys.exit(f"오류: 서버가 {response.status}로 답했습니다")
        if response.status == 401:
            raise LoginNeeded(f"{result.get('error')}. 먼저 tuxpvc login 을 실행하세요")
        if response.status != 200:
            sys.exit(f"오류: {result.get('error', response.status)}")
        return result

    def close(self):
        if self.conn:
            self.conn.close()


def poll_pump(session, inp, out):
    """HTTP 요청만으로 inp → 서버, 서버 → out을 잇는다. 중간 장비가 WebSocket을 막는 곳에서도 된다.

    보내는 쪽과 받는 쪽이 연결을 따로 써서, 받는 쪽이 기다리는 동안에도 키 입력이 바로 나간다.
    """
    try:
        relay = Poller(session).post("/ssh/open", {})["id"]
    except OSError as error:
        sys.exit(f"오류: 서버에 연결할 수 없습니다 ({error})")
    done = threading.Event()

    # 읽는 쪽과 보내는 쪽을 나눈다. 서버 답을 기다리는 동안에도 ssh의 출력(파이프, 최대 64KB)을 계속 비워 두고,
    # 보낼 때는 그동안 쌓인 것을 한 번에 최대 256KB씩 보낸다. 큰 파일을 올릴 때 왕복 한 번에 보내는 양이 늘어난다.
    pending, cond = bytearray(), threading.Condition()
    finished = []   # 입력이 끝나면 True 하나가 들어간다

    def collect():
        read = getattr(inp, "read1", inp.read)
        try:
            while not done.is_set():
                data = read(256 * 1024)
                with cond:
                    if not data:
                        finished.append(True)
                        cond.notify_all()
                        return
                    cond.wait_for(lambda: len(pending) < 4 * 1024 * 1024 or done.is_set())   # 너무 쌓이면 잠시 멈춘다
                    pending.extend(data)
                    cond.notify_all()
        except (OSError, ValueError):
            with cond:
                finished.append(True)
                cond.notify_all()

    def upload():
        sender = Poller(session)
        try:
            while not done.is_set():
                with cond:
                    cond.wait_for(lambda: pending or finished or done.is_set())
                    data = bytes(pending[:256 * 1024])
                    del pending[:256 * 1024]
                    cond.notify_all()
                if data:
                    if sender.post(f"/ssh/{relay}/up", {"data": base64.b64encode(data).decode()})["end"]:
                        return
                elif finished:
                    sender.post(f"/ssh/{relay}/eof", {})
                    return
        except (OSError, ValueError, SystemExit, http.client.HTTPException):
            done.set()
        finally:
            with cond:
                cond.notify_all()
            sender.close()

    threading.Thread(target=collect, daemon=True).start()
    threading.Thread(target=upload, daemon=True).start()
    receiver = Poller(session)
    try:
        while not done.is_set():
            result = receiver.post(f"/ssh/{relay}/down", {})
            if result.get("data"):
                out.write(base64.b64decode(result["data"]))
                out.flush()
            if result.get("end"):
                break
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        done.set()
        with cond:
            cond.notify_all()
        try:
            receiver.post(f"/ssh/{relay}/close", {})
        except (OSError, ValueError, SystemExit, http.client.HTTPException):
            pass
        receiver.close()


def proxy(args):
    """ssh의 ProxyCommand로 불린다. 표준 입출력을 서버의 jump host 중계에 잇는다.

    기본은 HTTP 요청 방식이다. 학교 앞단 장비가 WebSocket을 막지 않는 곳에서는 --websocket이 더 빠르다.
    """
    (pump if args.websocket else poll_pump)(load_session(), sys.stdin.buffer, sys.stdout.buffer)


def quote(path):
    return '"' + str(path).replace("%", "%%") + '"'


def ssh_config(item, identity=None, program=None, path=None):
    """이 환경에 접속하는 ssh 설정. jump host까지는 ProxyCommand(이 파일의 proxy)가 HTTPS로 잇는다.

    program·path를 주면(이 프로그램이 만든 파일을 ssh -F로 쓸 때) 두 번째 구간을 경로를 따옴표로 감싼 ProxyCommand로
    적는다. ProxyJump는 -F의 경로를 따옴표 없이 넘겨 경로에 공백이 있으면 깨진다.
    """
    script = Path(__file__).resolve()
    key = f"    IdentityFile {quote(Path(identity).expanduser())}\n    IdentitiesOnly yes\n" if identity else ""
    hop = (f"ProxyCommand {quote(program)} -F {quote(path)} -W %h:%p tux-jump" if path else "ProxyJump tux-jump")
    return (f"Host tux-jump\n    HostName tux-jump\n    User jump\n    HostKeyAlias tux-jump\n"
            f"    ProxyCommand {quote(sys.executable)} {quote(script)} proxy\n    ServerAliveInterval 30\n{key}\n"
            f"Host tux-env\n    HostName {item['host']}\n    User {item['login']}\n"
            f"    HostKeyAlias tux-{item['user_id']}\n    {hop}\n    ServerAliveInterval 30\n{key}")


def connect(args):
    """사용 중인 내 환경에 SSH로 접속한다. 홈페이지 주소(HTTPS)가 열리는 곳이면 어디서나 된다."""
    session = load_session()
    active = [x for x in call(session, "GET", "/requests") if x["state"] == "active"]
    if not active:
        sys.exit("사용 중인 환경이 없습니다. 승인되어 '사용 중'이 된 뒤에 접속하세요")
    if args.print_config:
        print("# ~/.ssh/config 에 붙여 넣으면 ssh tux-env 나 VS Code Remote-SSH로도 접속할 수 있습니다")
        print(ssh_config(active[0], args.identity))
        return
    program = shutil.which("ssh")
    if not program:
        sys.exit("ssh 프로그램을 찾을 수 없습니다. Windows는 설정 > 선택적 기능에서 'OpenSSH 클라이언트'를 설치하세요")
    SSH_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    SSH_CONFIG.write_text(ssh_config(active[0], args.identity, program, SSH_CONFIG), encoding="utf-8")
    print(f"{active[0]['login']}@{active[0]['host']} 에 접속합니다. 끝내려면 exit")
    print("처음 접속하면 서버 키를 믿을지 두 번 묻습니다. yes를 입력하세요")
    code = subprocess.call([program, "-F", str(SSH_CONFIG), "tux-env"])
    if code not in (0, 130):
        print(f"ssh가 오류로 끝났습니다 (코드 {code}). 키 파일이 기본 위치가 아니면 --identity 키파일 을 붙이세요")


def show(item, person=False):
    who = f" {item['user_id']} {item['name']}" if person else ""
    print(f"[{item['id']}]{who}  {STATES.get(item['state'], item['state'])}  "
          f"{item['storage']}GiB  {item['os']}  {item['size']}")
    print(f"     신청 {when(item['created_at'])}  만료 {when(item['expires_at'])}")
    if item["message"]:
        print(f"     안내: {item['message']}")
    if item["ssh"] and not person:
        print("     접속 (어디서나): python tuxpvc.py ssh")
        print(f"     같은 공유기 안에서: {item['ssh']}")


def status(args):
    items = call(load_session(), "GET", "/requests")
    for item in items:
        show(item)
    if not items:
        print("신청한 내역이 없습니다")


def extend(args):
    print(call(load_session(), "POST", "/extend")["message"])


def cancel(args):
    print(call(load_session(), "POST", "/cancel")["message"])


def admin_list(args):
    result = call(load_session(), "GET", "/admin/requests/all" if args.all else "/admin/requests")
    print(f"사용 {result['used']}GiB / 전체 {result['capacity']}GiB")
    for item in result["items"]:
        show(item, person=True)
    if not result["items"]:
        print("신청이 없습니다")


def admin_approve(args):
    print(call(load_session(), "POST", f"/admin/requests/{args.number}/approve")["message"])


def admin_reject(args):
    print(call(load_session(), "POST", f"/admin/requests/{args.number}/reject", {"reason": args.reason})["message"])


def admin_delete(args):
    """만든 볼륨을 강제로 지운다. 되돌릴 수 없으므로 학번을 다시 입력받는다 (--yes면 묻지 않음)."""
    session = load_session()
    items = call(session, "GET", "/admin/requests")["items"]
    target = next((x for x in items if x["id"] == args.number), None)
    if not target:
        sys.exit("목록에 없는 신청 번호입니다")
    if not args.yes:
        print(f"삭제할 볼륨: [{target['id']}] {target['user_id']} {target['name']}  {target['storage']}GiB  "
              f"({STATES.get(target['state'], target['state'])})")
        print("환경과 볼륨의 자료가 모두 사라지고 되살릴 수 없습니다.")
        if input("진행하려면 학번을 그대로 입력하세요: ").strip() != target["user_id"]:
            sys.exit("취소했습니다. 아무것도 바꾸지 않았습니다")
    print(call(session, "POST", f"/admin/requests/{args.number}/delete", {"reason": args.reason})["message"])


# ---------- 메뉴 ----------
INTRO = """
==================================================
  TUX Cloud
  SSH로 접속하는 나만의 서버와 저장 공간(PVC)을
  일주일 단위로 빌려 쓰는 동아리 서비스입니다.
=================================================="""

GUIDE = """[사용법]
  0. 동아리 홈페이지 계정으로 로그인합니다. 정회원으로 승인된 계정이어야 합니다.
  1. 'PVC 생성 신청'에서 OS, 크기, 용량, SSH 공개키를 고릅니다.
  2. 매주 월요일 09:00에 자동 승인됩니다. 관리자가 먼저 승인하거나 반려할 수도 있습니다.
  3. 준비되면 이메일이 옵니다. '내 환경에 SSH 접속'을 고르면 어디서나 접속됩니다.
     (ssh 프로그램이 필요합니다. Windows 10 이후에는 대부분 들어 있습니다)
  4. 만료 전에 '일주일 연장'을 하면 자료를 그대로 두고 계속 쓸 수 있습니다.

[꼭 알아 두세요]
  - 만료되면 자료가 모두 삭제되고 되살릴 수 없습니다. 중요한 자료는 따로 백업하세요.
  - 용량이 모자라면 예약되고, 다음 월요일에 먼저 할당됩니다.
  - 용량을 기다리는 예약이 있으면 연장할 수 없습니다.
  - 한 사람이 하나만 신청하거나 쓸 수 있습니다."""

BLANK = argparse.Namespace(url=None, id=None, allow_http=False, os=None, size=None, storage=None, key_file=None,
                           yes=False, all=False, identity=None, print_config=False)


def guide(args):
    print(GUIDE)


def menu_extend(args):
    status(args)
    if yes("\n사용 중인 볼륨을 일주일 연장할까요?"):
        extend(args)


def menu_cancel(args):
    status(args)
    if yes("\n승인 전인 신청을 취소할까요?"):
        cancel(args)


def pick_request(question, states=("pending", "waiting")):
    items = call(load_session(), "GET", "/admin/requests")["items"]
    items = [x for x in items if x["state"] in states]
    if not items:
        print("처리할 신청이 없습니다")
        return None
    return choose(question, [(x["id"], f"{x['user_id']} {x['name']}  {x['storage']}GiB  {x['os']}  {x['size']}"
                                       f"  ({STATES[x['state']]})") for x in items] + [(None, "뒤로")])


def menu_approve(args):
    number = pick_request("바로 승인할 신청")
    if number:
        admin_approve(argparse.Namespace(number=number))


def menu_reject(args):
    number = pick_request("반려할 신청")
    if number:
        reason = ask("신청자에게 보낼 사유", lambda x: None if 0 < len(x) <= 300 else "1~300자로 입력하세요")
        admin_reject(argparse.Namespace(number=number, reason=reason))


def menu_delete(args):
    number = pick_request("강제로 삭제할 볼륨", ("approved", "creating", "binding", "active"))
    if number:
        reason = ask("신청자에게 보낼 사유", lambda x: None if 0 < len(x) <= 300 else "1~300자로 입력하세요")
        admin_delete(argparse.Namespace(number=number, reason=reason, yes=False))


def menu():
    print(INTRO)
    while True:
        try:
            session = load_session()
        except LoginNeeded:
            session = {}
        signed_in = bool(session.get("token"))
        items = [(guide, "사용법"), (request, "PVC 생성 신청"), (capacity, "남은 용량 확인"),
                 (status, "내 신청과 접속 방법"), (connect, "내 환경에 SSH 접속"), (menu_extend, "일주일 연장"),
                 (menu_cancel, "신청 취소")]
        if session.get("admin"):
            items += [(admin_list, "[관리자] 신청 목록"), (menu_approve, "[관리자] 즉시 승인"),
                      (menu_reject, "[관리자] 반려"), (menu_delete, "[관리자] 볼륨 강제 삭제")]
        items += [(logout, "로그아웃") if signed_in else (login, "로그인"), (None, "끝내기")]
        try:
            who = f"{session.get('name', '')}님" if signed_in else "로그인하지 않음"
            action = choose(f"\n무엇을 할까요? ({who})", items)
            if action is None:
                return print("이용해 주셔서 감사합니다")
        except (KeyboardInterrupt, EOFError):
            return print("\n끝냅니다")
        print()
        try:
            if not signed_in and action not in (guide, login):
                print("먼저 로그인하세요")
                login(BLANK)
                print()
            try:
                action(BLANK)
            except LoginNeeded:
                if action is logout:
                    print("이미 로그아웃되어 있습니다")
                else:   # 12시간이 지나 만료됨
                    print("로그인이 만료되었습니다. 다시 로그인하세요")
                    login(argparse.Namespace(**{**vars(BLANK), "url": session.get("url"),
                                                "allow_http": session.get("allow_http", False)}))
                    print()
                    action(BLANK)
        except KeyboardInterrupt:
            print("\n중단했습니다")
        except EOFError:
            return print("\n끝냅니다")
        except SystemExit as stop:   # 오류 글을 보여 주고 메뉴로 돌아간다
            print(stop.code)
        try:
            input("\nEnter를 누르면 메뉴로 돌아갑니다 ")
        except (KeyboardInterrupt, EOFError):
            return print("\n끝냅니다")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tuxpvc", description="TUX Cloud PVC 신청")
    commands = parser.add_subparsers(dest="command", help="빼면 메뉴가 나온다")

    def add(group, name, function, text):
        p = group.add_parser(name, help=text)
        p.set_defaults(run=function)
        return p

    p = add(commands, "login", login, "동아리 계정으로 로그인")
    p.add_argument("--url", help="서버 주소")
    p.add_argument("--id", help="홈페이지 아이디 또는 학번")
    p.add_argument("--allow-http", action="store_true", help="암호화되지 않은 주소 허용 (시험용)")
    add(commands, "logout", logout, "로그아웃")
    p = add(commands, "request", request, "PVC 신청 (옵션을 빼면 하나씩 묻는다)")
    p.add_argument("--os")
    p.add_argument("--size")
    p.add_argument("--storage", help="GiB 정수")
    p.add_argument("--key-file", help="SSH 공개키 파일 (.pub)")
    p.add_argument("--yes", action="store_true", help="다시 묻지 않고 신청")
    add(commands, "capacity", capacity, "남은 용량 확인")
    add(commands, "status", status, "내 신청과 접속 명령 보기")
    p = add(commands, "ssh", connect, "내 환경에 SSH 접속 (홈페이지 주소가 열리는 곳이면 어디서나)")
    p.add_argument("--identity", help="SSH 개인키 파일 (기본 위치가 아닐 때)")
    p.add_argument("--print-config", action="store_true", help="~/.ssh/config용 설정만 출력 (VS Code 등)")
    p = add(commands, "proxy", proxy, "ssh가 내부에서 쓰는 중계 (직접 쓰지 않음)")
    p.add_argument("--websocket", action="store_true", help="WebSocket 방식 (앞단 장비가 막지 않는 곳에서만)")
    add(commands, "extend", extend, "일주일 연장")
    add(commands, "cancel", cancel, "승인 전 신청 취소")

    admin = commands.add_parser("admin", help="관리자 명령").add_subparsers(dest="admin_command", required=True)
    add(admin, "list", admin_list, "신청 목록").add_argument("--all", action="store_true", help="끝난 신청도 보기")
    add(admin, "approve", admin_approve, "즉시 승인").add_argument("number", type=int)
    p = add(admin, "reject", admin_reject, "즉시 반려")
    p.add_argument("number", type=int)
    p.add_argument("--reason", required=True, help="신청자에게 보낼 사유")
    p = add(admin, "delete", admin_delete, "만든 볼륨을 강제로 삭제 (자료가 사라짐)")
    p.add_argument("number", type=int)
    p.add_argument("--reason", required=True, help="신청자에게 보낼 사유")
    p.add_argument("--yes", action="store_true", help="학번을 다시 묻지 않고 삭제")

    args = parser.parse_args(argv)
    if args.command is None:
        return menu()
    try:
        args.run(args)
    except (KeyboardInterrupt, EOFError):
        sys.exit("\n중단했습니다")


if __name__ == "__main__":
    main()
