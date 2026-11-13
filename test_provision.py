"""provision.py 자체 확인. 실행: python test_provision.py  (클러스터와 틀 파일이 없어도 된다)"""
import yaml

from provision import InputError, check_user_id, clean_public_key, fill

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

print("모든 확인 통과")
