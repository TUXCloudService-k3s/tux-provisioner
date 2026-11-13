"""provision.py 자체 확인. 실행: python test_provision.py  (클러스터와 틀 파일이 없어도 된다)"""
import yaml

from kubernetes.dynamic.exceptions import ConflictError, NotFoundError

from provision import InputError, check_user_id, clean_public_key, create, delete_space, fill, find_space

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


# 6. create: 진짜 API 서버 대신, 무슨 요청을 받았는지 적어 두기만 하는 가짜를 넣어 순서를 본다
class FakeApi:
    def __init__(self, exists=False, fail_on=None):
        self.exists, self.fail_on, self.calls = exists, fail_on, []
        self.resources = self

    def get(self, api_version, kind):          # api.resources.get(...) 흉내
        return self

    def create(self, body, field_manager):     # Namespace 새로 만들기 흉내
        if self.exists:
            raise ConflictError(type("E", (), {"status": 409, "reason": "", "body": "", "headers": {}})())
        self.calls.append(("create", body["kind"]))

    def server_side_apply(self, resource, body, field_manager):
        if body["kind"] == self.fail_on:
            raise RuntimeError("일부러 낸 실패")
        self.calls.append(("apply", body["kind"]))

    def delete(self, name):
        self.calls.append(("delete", name))


OBJECTS = [
    {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "u-dev-x"}},
    {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "ssh", "namespace": "u-dev-x"}},
    {"apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": {"name": "workspace", "namespace": "u-dev-x"}},
]

api = FakeApi()                                 # 정상: Namespace를 만들고 나머지를 순서대로 보낸다
assert create(api, OBJECTS) == ["Namespace/u-dev-x", "Service/ssh", "StatefulSet/workspace"]
assert api.calls == [("create", "Namespace"), ("apply", "Service"), ("apply", "StatefulSet")]

api = FakeApi(exists=True)                      # 이미 있음: 거절하고, 아무 요청도 더 보내지 않는다 (지우지도 않는다)
assert rejected(lambda objects: create(api, objects), OBJECTS)
assert api.calls == []

api = FakeApi(fail_on="StatefulSet")            # 도중 실패: 방금 만든 Namespace를 지운다
try:
    create(api, OBJECTS)
    raise AssertionError("실패가 밖으로 전달되지 않음")
except RuntimeError:
    pass
assert api.calls == [("create", "Namespace"), ("apply", "Service"), ("delete", "u-dev-x")]


# 7. delete: 관리 표시가 있는 학생 공간만 지운다
class FakeSpaces:
    """Namespace 창구 흉내. spaces = {이름: (표시, 상태)}"""
    def __init__(self, spaces):
        self.spaces, self.deleted = spaces, []
        self.resources = self

    def get(self, name=None, **kind):          # api.resources.get(...)과 namespaces.get(name=...) 둘 다 흉내
        if name is None:
            return self
        if name not in self.spaces:
            raise NotFoundError(type("E", (), {"status": 404, "reason": "", "body": "", "headers": {}})())
        labels, phase = self.spaces[name]
        data = {"metadata": {"name": name, "uid": f"uid-{name}", "labels": labels}, "status": {"phase": phase}}
        return type("R", (), {"to_dict": lambda self: data})()

    def delete(self, name, body):
        self.deleted.append((name, body["preconditions"]["uid"]))


MANAGED = {"app.kubernetes.io/managed-by": "tux-provisioner"}
api = FakeSpaces({
    "u-dev-a": (MANAGED, "Active"),
    "u-dev-b": (None, "Active"),               # 표시 없음: 손으로 만든 공간
    "u-dev-c": (MANAGED, "Terminating"),
})
assert find_space(api, "a") == ("u-dev-a", "uid-u-dev-a")
for user_id in ["b", "c", "none", "../kube-system", "kube-system"]:
    assert rejected(lambda value: find_space(api, value), user_id), user_id
assert api.deleted == []                       # 확인만으로는 아무것도 지우지 않는다
delete_space(api, *find_space(api, "a"))
assert api.deleted == [("u-dev-a", "uid-u-dev-a")]   # 확인한 그 공간(고유 번호)만 지운다

print("모든 확인 통과")
