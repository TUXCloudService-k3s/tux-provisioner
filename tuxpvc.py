#!/usr/bin/env python3
"""TUX Cloud PVC 신청 CLI. 사용자 PC에서 돈다. Python 3.10 이상만 있으면 되고 설치할 라이브러리가 없다.

python tuxpvc.py 만 실행하면 메뉴가 나온다. 아래 명령을 바로 쓸 수도 있다.
사용자: login, request, status, extend, cancel, logout
관리자: admin list [--all], admin approve 번호, admin reject 번호 --reason "사유"
"""
import argparse
import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_URL = os.environ.get("TUXPVC_URL", "https://tux.cbnu.ac.kr/pvc")
SESSION = Path.home() / ".config" / "tuxpvc" / "session.json"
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


def show(item, person=False):
    who = f" {item['user_id']} {item['name']}" if person else ""
    print(f"[{item['id']}]{who}  {STATES.get(item['state'], item['state'])}  "
          f"{item['storage']}GiB  {item['os']}  {item['size']}")
    print(f"     신청 {when(item['created_at'])}  만료 {when(item['expires_at'])}")
    if item["message"]:
        print(f"     안내: {item['message']}")
    if item["ssh"] and not person:
        print(f"     접속: {item['ssh']}")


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
  3. 준비되면 이메일이 옵니다. '내 신청과 접속 방법'에 나오는 ssh 명령으로 접속하세요.
  4. 만료 전에 '일주일 연장'을 하면 자료를 그대로 두고 계속 쓸 수 있습니다.

[꼭 알아 두세요]
  - 만료되면 자료가 모두 삭제되고 되살릴 수 없습니다. 중요한 자료는 따로 백업하세요.
  - 용량이 모자라면 예약되고, 다음 월요일에 먼저 할당됩니다.
  - 용량을 기다리는 예약이 있으면 연장할 수 없습니다.
  - 한 사람이 하나만 신청하거나 쓸 수 있습니다."""

BLANK = argparse.Namespace(url=None, id=None, allow_http=False, os=None, size=None, storage=None, key_file=None,
                           yes=False, all=False)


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


def pick_request(question):
    items = call(load_session(), "GET", "/admin/requests")["items"]
    items = [x for x in items if x["state"] in ("pending", "waiting")]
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


def menu():
    print(INTRO)
    while True:
        try:
            session = load_session()
        except LoginNeeded:
            session = {}
        signed_in = bool(session.get("token"))
        items = [(guide, "사용법"), (request, "PVC 생성 신청"), (capacity, "남은 용량 확인"),
                 (status, "내 신청과 접속 방법"), (menu_extend, "일주일 연장"), (menu_cancel, "신청 취소")]
        if session.get("admin"):
            items += [(admin_list, "[관리자] 신청 목록"), (menu_approve, "[관리자] 즉시 승인"),
                      (menu_reject, "[관리자] 반려")]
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
    add(commands, "extend", extend, "일주일 연장")
    add(commands, "cancel", cancel, "승인 전 신청 취소")

    admin = commands.add_parser("admin", help="관리자 명령").add_subparsers(dest="admin_command", required=True)
    add(admin, "list", admin_list, "신청 목록").add_argument("--all", action="store_true", help="끝난 신청도 보기")
    add(admin, "approve", admin_approve, "즉시 승인").add_argument("number", type=int)
    p = add(admin, "reject", admin_reject, "즉시 반려")
    p.add_argument("number", type=int)
    p.add_argument("--reason", required=True, help="신청자에게 보낼 사유")

    args = parser.parse_args(argv)
    if args.command is None:
        return menu()
    try:
        args.run(args)
    except (KeyboardInterrupt, EOFError):
        sys.exit("\n중단했습니다")


if __name__ == "__main__":
    main()
