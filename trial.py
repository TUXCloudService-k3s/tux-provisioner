#!/usr/bin/env python3
"""홈페이지 없이 main에서 신청-승인-할당을 시험하는 도구. 시험용이며 배포 이미지에는 넣지 않는다.

python trial.py start [--fake]   임시 서버를 켠다 (--fake: 클러스터를 건드리지 않는 연습)
아래는 서버를 켜 둔 채 다른 터미널에서 실행한다.
python trial.py renew            월요일 자동 승인을 지금 한 번 일으킨다
python trial.py expire test      test의 사용 기간을 지금 끝낸다 (자료가 삭제됨)
python trial.py clean            시험으로 만든 것을 모두 지운다

자료는 이 폴더의 trial-data/에만 둔다. 운영 DB는 건드리지 않는다. 서버는 127.0.0.1에만 열려 밖에서 접속할 수 없다.
"""
import argparse
import logging
import secrets
import sqlite3
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

DATA = Path(__file__).resolve().parent / "trial-data"
USERS = (("test", "시험사용자", False), ("test2", "시험사용자2", False), ("test-admin", "시험관리자", True))


class FakeCluster:
    """아무것도 만들지 않고 만든 척만 한다."""
    def __init__(self):
        self.spaces = set()

    def exists(self, user_id):
        return user_id in self.spaces

    def create(self, row):
        self.spaces.add(row["user_id"])

    def ready(self, user_id):
        return True, "준비됨"

    def delete(self, user_id):
        gone = user_id not in self.spaces
        self.spaces.discard(user_id)
        return gone


def print_mail(address, subject, body):
    print(f"\n----- 이메일 (보내지 않고 화면에만) -----\n받는 사람: {address}\n제목: {subject}\n\n{body}"
          "----------------------------------------", flush=True)


def start(args):
    import server
    from members import SqliteMembers
    from service import Service

    if args.fake:
        cluster = FakeCluster()
        print("연습 모드: 클러스터를 건드리지 않습니다")
    else:
        from kubernetes import config

        from cluster import Cluster
        try:
            _, active = config.list_kube_config_contexts()
        except config.ConfigException:
            sys.exit("클러스터 신원 파일을 읽을 수 없습니다 (KUBECONFIG 또는 ~/.kube/config)")
        print(f"대상 클러스터: {active['name']} ({active['context']['cluster']})")
        print("승인하면 이 클러스터에 u-dev-test, u-dev-test2 공간과 볼륨이 실제로 만들어집니다")
        if input("계속하려면 yes 입력: ").strip() != "yes":
            sys.exit("취소했습니다")
        cluster = Cluster()

    DATA.mkdir(mode=0o700, exist_ok=True)
    # 연습과 진짜의 DB를 나눈다. 섞이면 연습에서 '지웠다'고 적고 진짜 공간을 남길 수 있다
    service = Service(str(DATA / ("fake.db" if args.fake else "real.db")), cluster, args.capacity,
                      "192.168.1.201:30022")
    members = SqliteMembers(str(DATA / "members.db"))
    wake = threading.Event()
    app = server.App(service, members, "", wake.set)
    try:
        web = ThreadingHTTPServer(("127.0.0.1", args.port), server.make_handler(app))
    except OSError:
        sys.exit(f"{args.port}번 포트를 쓸 수 없습니다. 이미 켜 두었는지 확인하거나 --port로 바꾸세요")

    print(f"\n시험 계정 (켤 때마다 비밀번호가 바뀝니다) / 전체 용량 {args.capacity}GiB")
    for user_id, name, admin in USERS:
        password = secrets.token_urlsafe(8)
        members.add(user_id, name, f"{user_id}@example.com", admin, password)
        print(f"  {user_id:<11} {password}")
    print(f"\n다른 터미널에서: python tuxpvc.py login --url http://localhost:{args.port}\n끄기: Ctrl-C\n", flush=True)

    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    server.send_mail = print_mail
    threading.Thread(target=server.work, args=(service, wake, True), daemon=True).start()
    try:
        web.serve_forever()
    except KeyboardInterrupt:
        print("\n서버를 껐습니다. 만든 환경은 남아 있습니다 (지우려면 다시 켜고 trial.py clean)")


def edit(args, sql, *values):
    path = DATA / ("fake.db" if args.fake else "real.db")
    if not path.exists():
        sys.exit("시험 DB가 없습니다. 먼저 trial.py start를 실행하세요 (연습 모드라면 여기에도 --fake)")
    db = sqlite3.connect(path, timeout=15)
    with db:
        cursor = db.execute(sql, values)
        result = cursor.fetchall(), cursor.rowcount
    db.close()
    return result


def renew(args):
    edit(args, "UPDATE meta SET value = value - 604800 WHERE key = 'last_renewal'")
    print("20초 안에 월요일 자동 승인이 실행됩니다. 진행은 tuxpvc.py status로 확인하세요")


def expire(args):
    _, changed = edit(args, "UPDATE volumes SET expires_at = ? WHERE user_id = ? AND state = 'active'",
                      int(time.time()), args.user)
    print("20초 안에 만료 처리하고 삭제합니다" if changed else "사용 중인 볼륨이 없습니다")


def clean(args):
    if input("시험으로 만든 환경과 자료를 모두 지웁니다. 계속하려면 yes 입력: ").strip() != "yes":
        sys.exit("취소했습니다")
    for _ in range(60):
        edit(args, "UPDATE volumes SET state = 'cancelled' WHERE state IN ('pending', 'waiting', 'approved')")
        edit(args, "UPDATE volumes SET state = 'deleting' WHERE state IN ('binding', 'active')")
        left, _ = edit(args, "SELECT user_id, state, message FROM volumes WHERE state IN ('creating', 'deleting')")
        if not left:
            return print("모두 지웠습니다. trial-data 폴더는 이제 지워도 됩니다")
        print("지우는 중:", ", ".join(f"{user} {message}".strip() for user, _, message in left), flush=True)
        time.sleep(5)
    sys.exit("5분 안에 끝나지 않았습니다. 서버(trial.py start)가 켜져 있는지 확인하세요")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="홈페이지 없이 시험하기")
    commands = parser.add_subparsers(dest="command", required=True)
    for function, text in ((start, "임시 서버 켜기"), (renew, "월요일 자동 승인을 지금"), (expire, "지금 만료"),
                           (clean, "시험 환경 모두 지우기")):
        p = commands.add_parser(function.__name__, help=text)
        p.set_defaults(run=function)
        p.add_argument("--fake", action="store_true", help="클러스터를 건드리지 않는 연습")
        if function is start:
            p.add_argument("--port", type=int, default=18000)
            p.add_argument("--capacity", type=int, default=3, help="시험용 전체 용량 GiB (기본 3)")
        if function is expire:
            p.add_argument("user", choices=["test", "test2"])
    args = parser.parse_args()
    args.run(args)
