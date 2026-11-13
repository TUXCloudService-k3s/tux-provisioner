"""provision.py 자체 확인. 실행: python test_provision.py  (클러스터가 없어도 된다. 틀은 templates/를 읽는다)"""
import yaml

from kubernetes.dynamic.exceptions import ConflictError, NotFoundError
from kubernetes.utils import parse_quantity

from provision import (IMAGES, SIZES, TEMPLATES_DIR, InputError, add_destination, build_values, check_capacity,
                       check_storage, check_user_id, clean_public_key, create, delete_space, destination, fill,
                       find_space, pod_request, remove_destination, render, status)

GOOD_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA me@laptop"
TEMPLATE = """
metadata:
  namespace: u-dev-${USER_ID}
spec:
  replicas: 1
  containers:
  - image: fixed/image
    env:
    - name: SSH_PUBLIC_KEY
      value: "${SSH_PUBLIC_KEY}"
"""


def rejected(function, value):
    try:
        function(value)
    except InputError:
        return True
    return False


# 1. 값이 제자리에 들어가고, 글이 아닌 값(숫자)은 그대로다
result = fill(yaml.safe_load(TEMPLATE), {"USER_ID": "test", "SSH_PUBLIC_KEY": "k"})
assert result["metadata"]["namespace"] == "u-dev-test"
assert result["spec"]["replicas"] == 1

# 2. 따옴표와 줄바꿈이 든 값을 넣어도 구조가 바뀌지 않는다 (이미지가 그대로, 값은 글 그대로 들어감)
evil = 'ssh-ed25519 AAAA"\n    image: "evil/image'
result = fill(yaml.safe_load(TEMPLATE), {"USER_ID": "test", "SSH_PUBLIC_KEY": evil})
container = result["spec"]["containers"][0]
assert container["image"] == "fixed/image"
assert container["env"][0]["value"] == evil
assert set(container) == {"image", "env"}

# 3. 값이 없는 자리표시가 있으면 조용히 넘어가지 않고 멈춘다
try:
    fill(yaml.safe_load(TEMPLATE), {"USER_ID": "test"})
    raise AssertionError("빠진 값을 알아채지 못함")
except KeyError:
    pass

# 4. 공개키: 메모는 버리고, 모양이 틀린 것은 거절한다
assert clean_public_key(GOOD_KEY) == GOOD_KEY.rsplit(" ", 1)[0]
assert rejected(clean_public_key, evil)                                   # 두 줄
assert rejected(clean_public_key, "-----BEGIN OPENSSH PRIVATE KEY-----")  # 개인키를 잘못 넣음
assert rejected(clean_public_key, GOOD_KEY.replace("ssh-ed25519", "ssh-rsa", 1))  # 종류와 키자료가 다름
assert rejected(clean_public_key, "ssh-ed25519 not-base64!")

# 5. 학번: Namespace 이름에 쓸 수 없는 글자는 거절한다
assert check_user_id("test") == "test"
for bad in ["", "Test", "a_b", "-a", "a-", "a.b", "a b", "a" * 58]:
    assert rejected(check_user_id, bad), bad


# 6. 키 목록 글 고치기 (jump host의 authorized_keys). 클러스터 없이 글만 본다
KEY_A, KEY_B = "ssh-ed25519 AAAAkeyA", "ssh-ed25519 AAAAkeyB"
D1, D2 = destination("u-dev-1"), destination("u-dev-2")
assert D1 == "ssh.u-dev-1.svc.cluster.local:22"

text = add_destination("", KEY_A, D1)                       # 빈 목록에 첫 줄
assert text == f'restrict,port-forwarding,permitopen="{D1}" {KEY_A}\n'
text = add_destination(text, KEY_B, D2)                     # 다른 키는 새 줄
assert text.count("\n") == 2
text = add_destination(text, KEY_A, D2)                     # 이미 있는 키: 같은 줄에 모으고, D2의 옛 주인(KEY_B)에서는 뺀다
assert text == f'restrict,port-forwarding,permitopen="{D1}",permitopen="{D2}" {KEY_A}\n'
assert add_destination(text, KEY_A, D2) == text             # 같은 일을 두 번 해도 그대로
text = remove_destination(text, D1)                         # 하나를 빼면 줄은 남고
assert text == f'restrict,port-forwarding,permitopen="{D2}" {KEY_A}\n'
assert remove_destination(text, D2) == ""                   # 마지막을 빼면 줄째로 사라진다 (허용 없는 줄을 남기지 않는다)
manual = "# 손으로 쓴 줄\nssh-ed25519 AAAAother no-options\n"   # 우리 모양이 아닌 줄은 글자 그대로 둔다
assert remove_destination(add_destination(manual, KEY_A, D1), D1) == manual


# 7. 가짜 클러스터: 진짜 API 서버 대신, 받은 요청을 적어 두기만 한다
def api_error(kind, status):
    return kind(type("E", (), {"status": status, "reason": "", "body": "", "headers": {}})())


def answer(data):
    return type("R", (), {"to_dict": lambda self: data})()


class FakeCluster:
    """spaces = {이름: (표시, 상태)}, keys = 키 목록 글, fail_on = 이 종류를 보낼 때 일부러 실패,
    nodes·pods = 목록 조회에 돌려줄 것, pod = 학생 공간의 workspace-0"""
    def __init__(self, spaces=None, keys="", fail_on=None, nodes=(), pods=(), pod=None):
        self.spaces, self.keys, self.fail_on, self.calls = dict(spaces or {}), keys, fail_on, []
        self.nodes, self.pods, self.pod = list(nodes), list(pods), pod
        self.resources = self

    def get(self, api_version, kind):          # api.resources.get(...): 그 종류의 창구를 돌려준다
        return FakeResource(self, kind)

    def server_side_apply(self, resource, body, field_manager):
        if body["kind"] == self.fail_on:
            raise RuntimeError("일부러 낸 실패")
        self.calls.append(("apply", body["kind"]))


class FakeResource:
    def __init__(self, cluster, kind):
        self.c, self.kind = cluster, kind

    def get(self, name=None, namespace=None):
        c = self.c
        if self.kind == "Node":
            return answer({"items": c.nodes})
        if self.kind == "Pod" and name is None:
            return answer({"items": c.pods})
        if self.kind == "Pod" and c.pod is not None:
            return answer(c.pod)
        if self.kind == "ConfigMap":
            return answer({"metadata": {"name": name, "resourceVersion": "1"}, "data": {"jump": c.keys}})
        if self.kind == "Namespace" and name in c.spaces:
            labels, phase = c.spaces[name]
            return answer({"metadata": {"name": name, "uid": f"uid-{name}", "labels": labels},
                           "status": {"phase": phase}})
        raise api_error(NotFoundError, 404)

    def create(self, body, field_manager):     # Namespace 새로 만들기
        if body["metadata"]["name"] in self.c.spaces:
            raise api_error(ConflictError, 409)
        self.c.calls.append(("create", body["kind"]))

    def replace(self, body, namespace):        # 키 목록 저장
        self.c.keys = body["data"]["jump"]
        self.c.calls.append(("keys", self.c.keys.count("\n")))

    def delete(self, name, body=None):
        self.c.calls.append(("delete", name, body and body["preconditions"]["uid"]))


MANAGED = {"app.kubernetes.io/managed-by": "tux-provisioner"}
OBJECTS = [
    {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "u-dev-x"}},
    {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "ssh", "namespace": "u-dev-x"}},
    {"apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": {"name": "workspace", "namespace": "u-dev-x"}},
]
DX = destination("u-dev-x")

# 8. create: 공간 → 나머지 → 키 줄 순서
api = FakeCluster()
assert create(api, OBJECTS, KEY_A)[-1] == f"jump host 키 줄 → {DX}"
assert api.calls == [("create", "Namespace"), ("apply", "Service"), ("apply", "StatefulSet"), ("keys", 1)]
assert api.keys == f'restrict,port-forwarding,permitopen="{DX}" {KEY_A}\n'

api = FakeCluster(spaces={"u-dev-x": (MANAGED, "Active")}, keys="그대로\n")   # 이미 있음: 거절, 아무 요청도 없음
assert rejected(lambda objects: create(api, objects, KEY_A), OBJECTS)
assert api.calls == [] and api.keys == "그대로\n"

api = FakeCluster(fail_on="StatefulSet")        # 도중 실패: 방금 만든 공간을 지우고, 키 줄은 남기지 않는다
try:
    create(api, OBJECTS, KEY_A)
    raise AssertionError("실패가 밖으로 전달되지 않음")
except RuntimeError:
    pass
assert api.calls == [("create", "Namespace"), ("apply", "Service"), ("delete", "u-dev-x", None)]
assert api.keys == ""

# 9. delete: 관리 표시가 있는 학생 공간만
api = FakeCluster(spaces={
    "u-dev-a": (MANAGED, "Active"),
    "u-dev-b": (None, "Active"),                # 표시 없음: 손으로 만든 공간
    "u-dev-c": (MANAGED, "Terminating"),
}, keys=add_destination(add_destination("", KEY_A, destination("u-dev-a")), KEY_B, D1))
assert find_space(api, "a") == ("u-dev-a", "uid-u-dev-a")
for user_id in ["b", "c", "none", "../kube-system", "kube-system"]:
    assert rejected(lambda value: find_space(api, value), user_id), user_id
assert api.calls == []                          # 확인만으로는 아무것도 바꾸지 않는다
delete_space(api, *find_space(api, "a"))
assert api.calls == [("keys", 1), ("delete", "u-dev-a", "uid-u-dev-a")]   # 키 줄을 먼저 빼고, 확인한 그 공간만 지운다
assert api.keys == f'restrict,port-forwarding,permitopen="{D1}" {KEY_B}\n'  # 남의 줄은 그대로


# 10. 예약량 세기: 본 컨테이너의 합과 초기 컨테이너 중 큰 쪽
def box(cpu=None, memory=None):
    requests = {k: v for k, v in (("cpu", cpu), ("memory", memory)) if v}
    return {"resources": {"requests": requests}} if requests else {}


assert pod_request({"containers": [box("250m", "512Mi"), box("250m", "512Mi")]}) == (0.5, 2**30)
assert pod_request({"containers": [box("250m", "512Mi")], "initContainers": [box("1", "256Mi")]}) == (1, 2**29)
assert pod_request({"containers": [box("500m", "1Gi")], "initContainers": [box()]},
                   {"cpu": "250m", "memory": "512Mi"}) == (0.5, 2**30)   # 안 적은 컨테이너는 기본값으로


# 11. 크기 확인: 최솟값, 그리고 "한 노드 안에" 들어가는가
def node(name, cpu, memory, ready="True", unschedulable=False):
    return {"metadata": {"name": name}, "spec": {"unschedulable": unschedulable},
            "status": {"allocatable": {"cpu": cpu, "memory": memory},
                       "conditions": [{"type": "Ready", "status": ready}]}}


def running(node_name, cpu, memory, phase="Running"):
    return {"spec": {"nodeName": node_name, "containers": [box(cpu, memory)]}, "status": {"phase": phase}}


def asking(cpu, memory):
    return [
        {"kind": "LimitRange", "spec": {"limits": [{"min": {"cpu": "250m", "memory": "512Mi"},
                                                    "defaultRequest": {"cpu": "250m", "memory": "512Mi"}}]}},
        {"kind": "StatefulSet", "spec": {"template": {"spec": {
            "initContainers": [box()], "containers": [box(cpu, memory)]}}}},
    ]


def fits(api, cpu, memory):
    return not rejected(lambda objects: check_capacity(api, objects), asking(cpu, memory))


api = FakeCluster(nodes=[node("n1", "2", "4Gi"), node("n2", "2", "4Gi")],
                  pods=[running("n1", "1500m", "1Gi"), running("n2", "500m", "3584Mi"),
                        running("n2", "1", "3Gi", phase="Succeeded")])     # 끝난 Pod는 세지 않는다
assert fits(api, "500m", "512Mi")               # n1에 CPU 500m, n2에 메모리 512Mi가 딱 남음
assert fits(api, "1500m", "512Mi")              # n2에 들어감
assert not fits(api, "1", "1Gi")                # CPU는 n2에, 메모리는 n1에만 남음: 한 노드 안에는 안 들어감
assert not fits(api, "100m", "512Mi")           # 최솟값보다 작음
assert not fits(FakeCluster(nodes=[node("n1", "2", "4Gi", ready="False"),
                                   node("n2", "2", "4Gi", unschedulable=True)]), "250m", "512Mi")  # 받는 노드가 없음

# 12. status: 상태를 글로
SPACE = {"u-dev-a": (MANAGED, "Active")}


def pod(conditions):
    return {"spec": {"containers": [{"image": IMAGES["rocky-10"]["image"]}]}, "status": {"conditions": conditions}}


assert status(FakeCluster(spaces=SPACE), "a") == ("u-dev-a", "만드는 중 (컨테이너가 아직 없습니다)", None)
assert status(FakeCluster(spaces=SPACE, pod=pod([{"type": "Ready", "status": "True"}])), "a")[1:] == ("준비됨", "rocky")
assert status(FakeCluster(spaces=SPACE, pod=pod([{"type": "Ready", "status": "False"}])), "a")[1].startswith("준비 중")
assert status(FakeCluster(spaces=SPACE, pod=pod(
    [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable"}])), "a")[1].startswith("대기 중")
assert status(FakeCluster(spaces={"u-dev-a": (MANAGED, "Terminating")}), "a")[1] == "지우는 중"
assert rejected(lambda value: status(FakeCluster(spaces={"u-dev-b": (None, "Active")}), value), "b")

# 13. 크기 목록과 스토리지: 목록에 없는 크기, 범위 밖·정수 아닌 스토리지는 거절
assert check_storage("10") == "10Gi" and check_storage(" 1 ") == "1Gi"
for bad in ["0", "21", "1.5", "10Gi", "-1", "", "²"]:
    assert rejected(check_storage, bad), bad
assert rejected(lambda size: build_values("test", "rocky-10", size, "10", GOOD_KEY), "huge")
assert rejected(lambda name: build_values("test", name, "nano", "10", GOOD_KEY), "windows")

# 14. 실제 틀: 값이 다 채워지고, 크기 목록이 모두 LimitRange min 이상이다 (min보다 작으면 API 서버가 거절함)
objects = render(TEMPLATES_DIR, build_values("test", "ubuntu-26.04", "small", "10", GOOD_KEY))
assert "${" not in yaml.safe_dump_all(objects)
minimum = next(o for o in objects if o["kind"] == "LimitRange")["spec"]["limits"][0]["min"]
for name, size in SIZES.items():
    assert all(parse_quantity(size[k]) >= parse_quantity(minimum[k]) for k in ("cpu", "memory")), name
resources = next(o for o in objects if o["kind"] == "StatefulSet")["spec"]["template"]["spec"]["containers"][0]["resources"]
assert resources == {"requests": {"cpu": "500m", "memory": "2Gi"}, "limits": {"memory": "2Gi"}}

print("모든 확인 통과")
