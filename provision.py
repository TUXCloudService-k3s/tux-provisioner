#!/usr/bin/env python3
"""tux-provisioner: 틀에 값을 채워 학생 공간과 사용자 환경을 만든다 (계획서 12장).

지금 있는 명령:
  render  값을 채운 결과를 화면에 출력한다. 클러스터에는 아무것도 보내지 않는다.
  create  값을 채운 결과를 클러스터에 만든다. 이미 있는 학번이면 거절한다.
  delete  학생 공간을 지운다. 컨테이너와 볼륨의 자료가 모두 사라지고 되살릴 수 없다.
  status  학생 공간이 준비되었는지 보여 준다. 아무것도 바꾸지 않는다.
"""
import argparse
import base64
import re
import sys
from pathlib import Path
from string import Template

import yaml
from kubernetes import config, dynamic
from kubernetes.client import ApiClient
from kubernetes.client.rest import ApiException
from kubernetes.dynamic.exceptions import ConflictError, NotFoundError
from kubernetes.utils import parse_quantity

# 사용자가 고를 수 있는 OS 목록. image = 이미지 주소:커밋 번호, user = 로그인 계정 이름 (계획서 11장).
# 이미지를 새로 만들면 여기의 커밋 번호를 바꾼다.
IMAGES = {
    "ubuntu-26.04": {
        "image": "ghcr.io/tuxcloudservice-k3s/ubuntu-26.04:c8c1a75674d712518c9843086d277e82de6ca473",
        "user": "ubuntu",
    },
    "rocky-10": {
        "image": "ghcr.io/tuxcloudservice-k3s/rocky-10:c8c1a75674d712518c9843086d277e82de6ca473",
        "user": "rocky",
    },
}
# 고를 수 있는 크기 목록 (계획서 12장, AWS 인스턴스 유형처럼). CPU = 보장되는 최소(상한 없음), 메모리 = 예약 = 상한.
# 가장 작은 것은 틀의 LimitRange min과 같다. 크기를 바꾸면 test_provision.py가 min 이상인지 확인한다.
SIZES = {
    "nano":   {"cpu": "250m", "memory": "512Mi"},
    "micro":  {"cpu": "250m", "memory": "1Gi"},
    "small":  {"cpu": "500m", "memory": "2Gi"},
    "medium": {"cpu": "1",    "memory": "4Gi"},
}
# 한 사람이 신청할 수 있는 최대 20GiB (2026-12-23 확정). 전체 120GiB(노드 디스크 150GiB × 0.8)를 최대치로 6명이 쓸 수 있다
STORAGE_GIB = (1, 20)                              # 스토리지(GiB) 범위. AWS EBS처럼 크기와 따로 정수로 받는다
STORAGE_CLASS = "longhorn"                         # 사용자 볼륨의 StorageClass (계획서 7장)
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"   # 틀은 코드 옆에 있다 (이미지에도 함께 들어감)
TEMPLATE_FILES = ["tenant.yaml", "workspace.yaml"]  # 순서대로 읽는다: 학생 공간 먼저, 그 안의 환경 다음
FIELD_MANAGER = "tux-provisioner"                  # API 서버에 남는 이름: "이 값은 누가 정했는가"
MANAGED_LABEL = ("app.kubernetes.io/managed-by", "tux-provisioner")  # 틀이 학생 공간에 붙이는 관리 표시

# jump host의 키 목록 (계획서 10장): ConfigMap tux-dev/jump-host-authorized-keys의 jump 칸, 한 줄에 공개키 하나.
JUMP_NAMESPACE, JUMP_CONFIGMAP, JUMP_ENTRY = "tux-dev", "jump-host-authorized-keys", "jump"
KEY_LINE_OPTIONS = "restrict,port-forwarding"      # 줄마다 거는 제한: 연결 전달만 허용

# 받아들이는 공개키 종류 (OpenSSH가 쓰는 이름)
KEY_TYPES = {
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
}


class InputError(ValueError):
    """사용자 입력이 규칙에 맞지 않을 때."""


def check_user_id(user_id):
    # 학번은 Namespace 이름 u-dev-<학번>에 들어간다. 이름 규칙: 영어 소문자·숫자·'-', 처음과 끝은 글자·숫자, 63자 이하.
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,55}[a-z0-9])?", user_id):
        raise InputError("학번은 영어 소문자·숫자·'-'만 쓸 수 있고, 57자 이하여야 합니다")
    return user_id


def check_storage(value):
    """스토리지 GiB 정수를 확인하고 틀에 넣을 모양('10Gi')으로 돌려준다."""
    text = str(value).strip()
    low, high = STORAGE_GIB
    if not re.fullmatch(r"[0-9]{1,5}", text) or not low <= int(text) <= high:
        raise InputError(f"스토리지는 {low}–{high} 사이의 정수(GiB)여야 합니다")
    return f"{int(text)}Gi"


def clean_public_key(text):
    """공개키 한 줄을 확인하고 '종류 키자료'만 남겨 돌려준다 (뒤의 메모는 버린다)."""
    lines = text.strip().splitlines()
    parts = lines[0].split() if len(lines) == 1 else []
    if len(parts) < 2:
        raise InputError("공개키는 '종류 키자료' 모양의 한 줄이어야 합니다 (.pub 파일의 내용)")
    key_type, blob = parts[0], parts[1]
    if key_type not in KEY_TYPES:
        raise InputError("받아들이지 않는 공개키 종류입니다")
    try:
        raw = base64.b64decode(blob, validate=True)
    except ValueError:
        raise InputError("공개키의 키자료가 base64가 아닙니다") from None
    # 키자료의 맨 앞에는 '이름 길이(4바이트) + 종류 이름'이 들어 있다 (RFC 4253 6.6). 앞의 종류와 같아야 한다.
    size = int.from_bytes(raw[:4], "big")
    if raw[4:4 + size] != key_type.encode():
        raise InputError("공개키의 종류와 키자료가 서로 맞지 않습니다")
    return f"{key_type} {blob}"


def fill(node, values):
    """YAML로 읽은 구조를 돌면서, 글로 된 값 안의 ${이름}만 바꾼다. 구조(이름표, 목록의 모양)는 건드리지 않는다."""
    if isinstance(node, str):
        return Template(node).substitute(values)  # 값이 없는 ${이름}이 있으면 KeyError로 멈춘다
    if isinstance(node, list):
        return [fill(item, values) for item in node]
    if isinstance(node, dict):
        return {key: fill(value, values) for key, value in node.items()}
    return node                                   # 숫자, 참·거짓, 빈 값은 그대로


def render(templates_dir, values):
    """틀 파일들을 읽어 값을 채운 객체 목록을 돌려준다."""
    objects = []
    for name in TEMPLATE_FILES:
        text = (Path(templates_dir) / name).read_text(encoding="utf-8")
        for document in yaml.safe_load_all(text):  # 파일 하나에 '---'로 나뉜 객체가 여러 개 있다
            if document is not None:
                objects.append(fill(document, values))
    return objects


def build_values(user_id, os_name, size, storage, key_text):
    """입력을 확인하고, 틀의 자리표시 7종에 넣을 값을 만든다. 명령과 웹 폼이 함께 쓴다."""
    if os_name not in IMAGES:
        raise InputError(f"고를 수 있는 OS: {', '.join(IMAGES)}")
    if size not in SIZES:
        raise InputError(f"고를 수 있는 크기: {', '.join(SIZES)}")
    return {
        "USER_ID": check_user_id(user_id),
        "IMAGE": IMAGES[os_name]["image"],
        "CPU": SIZES[size]["cpu"],
        "MEMORY": SIZES[size]["memory"],
        "STORAGE": check_storage(storage),
        "STORAGE_CLASS": STORAGE_CLASS,
        "SSH_PUBLIC_KEY": clean_public_key(key_text),
    }


def connect():
    """API 서버와 주고받을 준비를 한다.

    Pod 안이면 쿠버네티스가 넣어 준 서비스 계정 토큰을 쓰고,
    아니면(main에서 명령으로 실행) 신원 파일(KUBECONFIG 또는 ~/.kube/config)을 쓴다.
    """
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return dynamic.DynamicClient(ApiClient())


def destination(space_name):
    """jump host가 이 공간으로 넘겨도 되는 목적지. 틀의 Service ssh(22번)를 가리킨다."""
    return f"ssh.{space_name}.svc.cluster.local:22"


def split_key_line(line):
    """키 목록의 한 줄을 (목적지 목록, 공개키)로 나눈다. 우리가 쓰는 모양이 아니면 None (그 줄은 건드리지 않는다)."""
    parts = line.split()
    if len(parts) < 3 or "permitopen=" not in parts[0]:
        return None
    return re.findall(r'permitopen="([^"]+)"', parts[0]), f"{parts[1]} {parts[2]}"


def join_key_line(destinations, public_key):
    opens = ",".join(f'permitopen="{d}"' for d in destinations)
    return f"{KEY_LINE_OPTIONS},{opens} {public_key}"


def remove_destination(text, dest):
    """키 목록 글에서 dest로 가는 허용을 모두 뺀다. 허용이 하나도 안 남은 줄은 줄째로 지운다."""
    lines = []
    for line in text.splitlines():
        parsed = split_key_line(line)
        if parsed is None or dest not in parsed[0]:
            lines.append(line)                     # 관계없는 줄은 글자 그대로 둔다
            continue
        rest = [d for d in parsed[0] if d != dest]
        if rest:
            lines.append(join_key_line(rest, parsed[1]))
    return "".join(line + "\n" for line in lines)


def add_destination(text, public_key, dest):
    """키 목록 글에 'public_key는 dest로 갈 수 있다'를 더한다. 같은 키의 줄이 있으면 그 줄에 더한다.

    같은 키가 두 줄이면 sshd는 첫 줄의 제한만 쓰므로(계획서 11장) 한 줄에 모은다.
    """
    lines, found = [], False
    for line in remove_destination(text, dest).splitlines():   # 이 목적지의 옛 허용(이전 주인)을 먼저 뺀다
        parsed = split_key_line(line)
        if parsed is not None and parsed[1] == public_key and not found:
            line, found = join_key_line(parsed[0] + [dest], public_key), True
        lines.append(line)
    if not found:
        lines.append(join_key_line([dest], public_key))
    return "".join(line + "\n" for line in lines)


def update_key_lines(api, change):
    """키 목록을 읽어 change(옛 글) → 새 글로 바꿔 저장한다. 그 사이 다른 누가 고쳤으면 다시 읽어서 한다."""
    configmaps = api.resources.get(api_version="v1", kind="ConfigMap")
    for _ in range(5):
        current = configmaps.get(name=JUMP_CONFIGMAP, namespace=JUMP_NAMESPACE).to_dict()
        data = current.get("data") or {}
        old = data.get(JUMP_ENTRY, "")
        new = change(old)
        if new == old:
            return
        current["data"] = {**data, JUMP_ENTRY: new}
        try:
            # 읽을 때의 판 번호(resourceVersion)가 함께 간다. 그 사이 바뀌었으면 API 서버가 409로 거절한다.
            configmaps.replace(body=current, namespace=JUMP_NAMESPACE)
            return
        except ConflictError:
            continue
    raise RuntimeError("키 목록을 고치지 못했습니다 (다른 변경과 계속 겹침)")


def pod_request(spec, default=None):
    """Pod 하나가 예약하는 (CPU, 메모리)를 쿠버네티스와 같은 방법으로 센다.

    본 컨테이너들의 합과, 초기 컨테이너 중 가장 큰 것 가운데 큰 쪽이다 (초기 컨테이너는 먼저 실행되고 끝나므로).
    default: 예약을 안 적은 컨테이너에 넣을 값 (LimitRange의 defaultRequest).
    """
    # ponytail: 계속 도는 초기 컨테이너(sidecar)와 Pod overhead는 세지 않는다. 그런 Pod가 생기면 여기에 더한다.
    def one(container):
        requests = (container.get("resources") or {}).get("requests") or {}
        return [parse_quantity(requests.get(key) or (default or {}).get(key) or 0) for key in ("cpu", "memory")]

    main = [one(c) for c in spec.get("containers") or []]
    init = [one(c) for c in spec.get("initContainers") or []]
    return tuple(max(sum(r[i] for r in main), max((r[i] for r in init), default=0)) for i in (0, 1))


def check_capacity(api, objects):
    """만들기 전에 확인한다: 크기가 최솟값 이상인가, 한 노드 안에 들어갈 자리가 있는가. 아무것도 바꾸지 않는다."""
    limits = next(obj for obj in objects if obj["kind"] == "LimitRange")["spec"]["limits"][0]
    spec = next(obj for obj in objects if obj["kind"] == "StatefulSet")["spec"]["template"]["spec"]

    asked = spec["containers"][0]["resources"]["requests"]
    if any(parse_quantity(asked[key]) < parse_quantity(limits["min"][key]) for key in ("cpu", "memory")):
        raise InputError(f"최소 크기는 CPU {limits['min']['cpu']}, 메모리 {limits['min']['memory']}입니다")

    need = pod_request(spec, limits.get("defaultRequest"))
    nodes = api.resources.get(api_version="v1", kind="Node").get().to_dict()["items"]
    pods = api.resources.get(api_version="v1", kind="Pod").get().to_dict()["items"]
    free = {}
    # ponytail: 노드의 taint는 보지 않는다 (지금 두 노드에 없음). taint를 쓰게 되면 여기서 걸러야 한다.
    for node in nodes:
        ready = any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"].get("conditions") or [])
        if node["spec"].get("unschedulable") or not ready:
            continue                               # 새 Pod를 받지 않는 노드
        name = node["metadata"]["name"]
        used = [pod_request(pod["spec"]) for pod in pods
                if pod["spec"].get("nodeName") == name and pod["status"].get("phase") not in ("Succeeded", "Failed")]
        allocatable = node["status"]["allocatable"]   # 노드가 Pod에 내줄 수 있는 양
        free[name] = (parse_quantity(allocatable["cpu"]) - sum(u[0] for u in used),
                      parse_quantity(allocatable["memory"]) - sum(u[1] for u in used))
    if not any(cpu >= need[0] and memory >= need[1] for cpu, memory in free.values()):
        left = ", ".join(f"{name}: CPU {int(cpu * 1000)}m / 메모리 {int(memory / 2**20)}Mi"
                         for name, (cpu, memory) in free.items())
        raise InputError(f"한 노드 안에 이 크기가 들어갈 자리가 없습니다. 지금 남은 양 — {left}")


def create(api, objects, public_key):
    """객체들을 클러스터에 만들고 jump host 키 목록에 한 줄을 더한다.

    이미 있는 학번이면 아무것도 바꾸지 않고 거절한다. 만든 것의 이름 목록을 돌려준다.
    """
    namespace = next(obj for obj in objects if obj["kind"] == "Namespace")
    name = namespace["metadata"]["name"]
    namespaces = api.resources.get(api_version="v1", kind="Namespace")

    # 1. Namespace는 "새로 만들기"로 보낸다. 같은 이름이 있으면 API 서버가 409로 거절한다.
    try:
        namespaces.create(body=namespace, field_manager=FIELD_MANAGER)
    except ConflictError:
        raise InputError("이미 있는 학번입니다. 아무것도 바꾸지 않았습니다") from None
    done = [f"Namespace/{name}"]

    # 2. 나머지는 Server-Side Apply로 보낸다 ("이 모양이 되게 해 달라").
    try:
        for obj in objects:
            if obj is namespace:
                continue
            resource = api.resources.get(api_version=obj["apiVersion"], kind=obj["kind"])
            api.server_side_apply(resource, body=obj, field_manager=FIELD_MANAGER)
            done.append(f"{obj['kind']}/{obj['metadata']['name']}")
        # 3. jump host 키 목록에 "이 공개키는 이 공간의 SSH로 갈 수 있다"를 더한다.
        update_key_lines(api, lambda text: add_destination(text, public_key, destination(name)))
        done.append(f"jump host 키 줄 → {destination(name)}")
    except BaseException:
        # 4. 도중에 실패하면(Ctrl-C 포함) 이 실행이 방금 만든 Namespace를 지운다. 안에 만든 것도 함께 지워진다.
        print(f"실패: {name}을(를) 다시 지웁니다", file=sys.stderr)
        try:                                       # 키 줄이 이미 들어갔을 수 있으므로 먼저 뺀다
            update_key_lines(api, lambda text: remove_destination(text, destination(name)))
        finally:
            namespaces.delete(name=name)           # 키 줄 정리가 실패해도 공간은 지운다
        raise
    return done


def get_space(api, user_id):
    """학번으로 학생 공간을 찾아 (이름, 내용)을 돌려준다. 이 서비스가 만든 공간이 아니면 거절한다."""
    name = f"u-dev-{check_user_id(user_id)}"       # 이름은 여기서 조립한다. Namespace 이름을 직접 받지 않는다
    try:
        space = api.resources.get(api_version="v1", kind="Namespace").get(name=name).to_dict()
    except NotFoundError:
        raise InputError("없는 학번입니다") from None
    labels = space["metadata"].get("labels") or {}
    if labels.get(MANAGED_LABEL[0]) != MANAGED_LABEL[1]:
        raise InputError("이 서비스가 만든 공간이 아닙니다")
    return name, space


def status(api, user_id):
    """학생 공간의 상태를 (이름, 상태 글, 로그인 계정)으로 돌려준다. 아무것도 바꾸지 않는다."""
    name, space = get_space(api, user_id)
    if space.get("status", {}).get("phase") == "Terminating":
        return name, "지우는 중", None
    try:   # StatefulSet workspace의 Pod 이름은 항상 workspace-0
        pod = api.resources.get(api_version="v1", kind="Pod").get(name="workspace-0", namespace=name).to_dict()
    except NotFoundError:
        return name, "만드는 중 (컨테이너가 아직 없습니다)", None
    # ponytail: 표에 없는 옛 이미지면 계정을 모른다. 이미지 꼬리표를 바꾸기 시작하면 계정 이름을 공간에 적어 둔다.
    image = pod["spec"]["containers"][0]["image"]
    user = next((entry["user"] for entry in IMAGES.values() if entry["image"] == image), None)
    conditions = {c["type"]: c for c in pod.get("status", {}).get("conditions") or []}
    if conditions.get("Ready", {}).get("status") == "True":
        text = "준비됨"
    elif conditions.get("PodScheduled", {}).get("reason") == "Unschedulable":
        text = "대기 중: 노드에 자리가 없습니다"
    else:
        text = "준비 중 (처음 시작할 때는 2–3분 걸립니다)"
    return name, text, user


def find_space(api, user_id):
    """지워도 되는 학생 공간인지 확인하고 (이름, 고유 번호)를 돌려준다. 아무것도 바꾸지 않는다."""
    name, space = get_space(api, user_id)
    if space.get("status", {}).get("phase") == "Terminating":
        raise InputError("이미 지우는 중입니다")
    return name, space["metadata"]["uid"]


def delete_space(api, name, uid):
    """확인한 바로 그 공간을 지운다. 안의 컨테이너·볼륨 요청도 함께 지워진다."""
    # 키 줄을 먼저 뺀다. 공간만 지워지고 키 줄이 남으면, 같은 학번을 다음에 받은 사람의 공간에 옛 키가 통한다.
    update_key_lines(api, lambda text: remove_destination(text, destination(name)))
    namespaces = api.resources.get(api_version="v1", kind="Namespace")
    # preconditions.uid: 확인한 뒤 같은 이름의 다른 공간으로 바뀌었다면 API 서버가 거절한다
    options = {"apiVersion": "v1", "kind": "DeleteOptions", "preconditions": {"uid": uid}}
    namespaces.delete(name=name, body=options)


def main(argv=None):
    parser = argparse.ArgumentParser(description="tux-cloud 학생 환경 프로비저닝")
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("status", help="학생 공간이 준비되었는지 보여 준다")
    p.add_argument("--id", required=True, help="학번")

    p = commands.add_parser("delete", help="학생 공간을 지운다 (자료가 모두 사라짐)")
    p.add_argument("--id", required=True, help="학번")
    p.add_argument("--yes", action="store_true", help="이름을 다시 묻지 않고 지운다")

    for command, text in [
        ("render", "값을 채운 결과를 출력한다 (클러스터에 보내지 않음)"),
        ("create", "값을 채운 결과를 클러스터에 만든다 (이미 있는 학번이면 거절)"),
    ]:
        p = commands.add_parser(command, help=text)   # 두 명령은 같은 값을 받는다
        p.add_argument("--id", required=True, help="학번 (시험은 test)")
        p.add_argument("--os", required=True, help=f"OS: {', '.join(IMAGES)}")
        p.add_argument("--size", required=True, help=f"크기: {', '.join(SIZES)}")
        p.add_argument("--storage", required=True, help=f"스토리지 GiB 정수 ({STORAGE_GIB[0]}–{STORAGE_GIB[1]}), 예: 10")
        p.add_argument("--key-file", required=True, help="SSH 공개키 파일 (.pub)")
        p.add_argument("--templates", default=str(TEMPLATES_DIR), help="틀 폴더")

    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            name, text, user = status(connect(), args.id)
            print(f"상태: {text}")
            print(f"접속 목적지: {destination(name).removesuffix(':22')}  (jump host를 거쳐서)")
            print(f"로그인 계정: {user or '알 수 없음'}")
            return
        if args.command == "delete":
            api = connect()
            name, uid = find_space(api, args.id)
            if not args.yes:
                print(f"지울 공간: {name}  (컨테이너와 볼륨의 자료가 모두 사라지고 되살릴 수 없습니다)")
                try:
                    answer = input("진행하려면 위 이름을 그대로 입력하세요: ")
                except EOFError:
                    answer = ""
                if answer.strip() != name:
                    sys.exit("취소했습니다. 아무것도 바꾸지 않았습니다")
            delete_space(api, name, uid)
            print(f"지우기 시작함: {name}  (다 지워졌는지는 kubectl get ns {name} 으로 확인)")
            return
        try:
            key_text = Path(args.key_file).expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise InputError("공개키 파일을 읽을 수 없습니다") from None
        values = build_values(args.id, args.os, args.size, args.storage, key_text)
        objects = render(Path(args.templates).expanduser(), values)
        if args.command == "render":
            yaml.safe_dump_all(objects, sys.stdout, sort_keys=False, allow_unicode=True)
            return
        api = connect()
        check_capacity(api, objects)
        for line in create(api, objects, values["SSH_PUBLIC_KEY"]):
            print(f"만듦: {line}")
        print(f"로그인 계정: {IMAGES[args.os]['user']}")
        print(f"준비까지 2–3분 걸립니다. 확인: provision.py status --id {args.id}")
    except InputError as error:
        sys.exit(f"입력 오류: {error}")
    except config.ConfigException:
        sys.exit("오류: 클러스터 신원 파일을 읽을 수 없습니다 (KUBECONFIG 또는 ~/.kube/config)")
    except ApiException as error:   # API 서버가 요청을 거절함. 이유만 한 줄로 보여 준다
        reason = error.summary() if hasattr(error, "summary") else error.reason
        sys.exit(f"오류: API 서버가 거절했습니다 ({error.status}): {reason}")


if __name__ == "__main__":
    main()
