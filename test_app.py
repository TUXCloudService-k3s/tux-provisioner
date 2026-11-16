"""app.py 자체 확인. 클러스터 없이, 임시 SQLite 파일과 가짜 provision 함수로 돈다.
실행: python test_app.py  (시험 전용으로 httpx가 더 필요하다: pip install httpx — requirements.txt에는 넣지 않는다)
"""
import os
import re
import tempfile

os.environ["TUX_DB"] = os.path.join(tempfile.mkdtemp(), "requests.db")   # app을 불러오기 전에 정해야 한다
os.environ["ADMIN_PASSWORD"] = "dummy-for-test"

from fastapi.testclient import TestClient   # noqa: E402

import app                                   # noqa: E402
import provision                             # noqa: E402

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA me@laptop"
created, full = [], [True]


def fake_capacity(api, objects):
    if full[0]:
        raise provision.InputError("한 노드 안에 이 크기가 들어갈 자리가 없습니다")


# 진짜 클러스터 대신: 연결은 아무것도 아닌 값, 만들기는 기록만, 상태는 늘 준비됨
app.api = lambda: None
provision.check_capacity = fake_capacity
provision.create = lambda api, objects, key: created.append(objects[0]["metadata"]["name"])
provision.status = lambda api, user_id: (f"u-dev-{user_id}", "준비됨", "ubuntu")

client = TestClient(app.app)
ADMIN = ("admin", "dummy-for-test")


def apply(**changes):
    data = {"user_id": "test", "os_name": "ubuntu-26.04", "size": "small", "storage": "10", "public_key": KEY}
    return client.post("/apply", data={**data, **changes}, follow_redirects=False)


# 1. 신청 화면과 신청: 잘못된 입력은 400, 맞으면 신청 번호 주소로 보낸다
assert "medium (1 CPU / 4Gi)" in client.get("/").text
assert apply(public_key="not a key").status_code == 400
assert apply(size="huge").status_code == 400
assert apply(storage="999").status_code == 400
answer = apply()
assert answer.status_code == 303
status_url = answer.headers["location"]
assert re.fullmatch(r"/requests/[A-Za-z0-9_-]{22}", status_url)
assert "승인 대기" in client.get(status_url).text
assert client.get("/requests/nosuch").status_code == 404

# 2. 관리자 화면: 비밀번호가 없거나 틀리면 401
assert client.get("/admin").status_code == 401
assert client.get("/admin", auth=("admin", "wrong")).status_code == 401
assert client.get("/admin", auth=("root", "dummy-for-test")).status_code == 401
assert "<td>test<td>" in client.get("/admin", auth=ADMIN).text
request_id = status_url.rsplit("/", 1)[1]
assert client.post(f"/admin/{request_id}/approve").status_code == 401   # 승인도 비밀번호가 있어야

# 3. 승인: 자리가 없으면 대기로 돌아가고 이유가 남는다
client.post(f"/admin/{request_id}/approve", auth=ADMIN)
assert created == [] and "자리가 없습니다" in client.get("/admin", auth=ADMIN).text
assert "승인 대기" in client.get(status_url).text

# 4. 자리가 생기면 승인 → 만들기 한 번, 학생 화면에 접속 명령. 다시 눌러도 두 번 만들지 않는다
full[0] = False
client.post(f"/admin/{request_id}/approve", auth=ADMIN)
client.post(f"/admin/{request_id}/approve", auth=ADMIN)
assert created == ["u-dev-test"]
page = client.get(status_url).text
assert "승인됨" in page and "ssh -J jump@192.168.1.201:30022 ubuntu@ssh.u-dev-test.svc.cluster.local" in page

# 5. 거절: 대기 중인 것만, 거절된 것은 승인할 수 없다
other = apply(user_id="test2").headers["location"].rsplit("/", 1)[1]
client.post(f"/admin/{other}/reject", auth=ADMIN)
client.post(f"/admin/{other}/approve", auth=ADMIN)
assert created == ["u-dev-test"] and "거절됨" in client.get(f"/requests/{other}").text
assert "대기 중인 신청이 없습니다" in client.get("/admin", auth=ADMIN).text

# 6. 비밀번호가 설정되지 않으면 아무도 못 들어온다
os.environ["ADMIN_PASSWORD"] = ""
assert client.get("/admin", auth=("admin", "")).status_code == 401

print("모든 확인 통과")
