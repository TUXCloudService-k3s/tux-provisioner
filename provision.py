#!/usr/bin/env python3
"""tux-provisioner: 틀에 값을 채워 학생 공간과 사용자 환경을 만든다 (계획서 12장).

지금 있는 명령:
  render  값을 채운 결과를 화면에 출력한다. 클러스터에는 아무것도 보내지 않는다.
"""
import argparse
import base64
import re
import sys
from pathlib import Path
from string import Template

import yaml

# 사용자가 고를 수 있는 OS 목록. image = 이미지 주소:커밋 번호, user = 로그인 계정 이름 (계획서 11장).
# 이미지를 새로 만들면 여기의 커밋 번호를 바꾼다.
IMAGES = {
    "ubuntu-26.04": {
        "image": "ghcr.io/tuxcloudservice-k3s/ubuntu-26.04:6751cb6f10a81b965957ba3577d32f5145a69b5d",
        "user": "ubuntu",
    },
    "rocky-10": {
        "image": "ghcr.io/tuxcloudservice-k3s/rocky-10:c8c1a75674d712518c9843086d277e82de6ca473",
        "user": "rocky",
    },
}
STORAGE_CLASS = "longhorn"                         # 사용자 볼륨의 StorageClass (계획서 7장)
TEMPLATE_FILES = ["tenant.yaml", "workspace.yaml"]  # 순서대로 읽는다: 학생 공간 먼저, 그 안의 환경 다음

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


def check_size(name, value, pattern):
    if not re.fullmatch(pattern, value):
        raise InputError(f"{name} 값의 모양이 맞지 않습니다")
    return value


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


def build_values(args):
    """명령의 인자를 확인하고, 틀의 자리표시 7종에 넣을 값을 만든다."""
    if args.os not in IMAGES:
        raise InputError(f"고를 수 있는 OS: {', '.join(IMAGES)}")
    try:
        key_text = Path(args.key_file).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise InputError("공개키 파일을 읽을 수 없습니다") from None
    return {
        "USER_ID": check_user_id(args.id),
        "IMAGE": IMAGES[args.os]["image"],
        "CPU": check_size("CPU", args.cpu, r"[1-9][0-9]{0,4}m|[1-9][0-9]?"),          # 예: 500m, 2
        "MEMORY": check_size("메모리", args.memory, r"[1-9][0-9]{0,5}(Mi|Gi)"),        # 예: 512Mi, 2Gi
        "STORAGE": check_size("스토리지", args.storage, r"[1-9][0-9]{0,5}(Mi|Gi)"),    # 예: 10Gi
        "STORAGE_CLASS": STORAGE_CLASS,
        "SSH_PUBLIC_KEY": clean_public_key(key_text),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="tux-cloud 학생 환경 프로비저닝")
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("render", help="값을 채운 결과를 출력한다 (클러스터에 보내지 않음)")
    p.add_argument("--id", required=True, help="학번 (시험은 test)")
    p.add_argument("--os", required=True, help=f"OS: {', '.join(IMAGES)}")
    p.add_argument("--cpu", required=True, help="예: 500m")
    p.add_argument("--memory", required=True, help="예: 1Gi")
    p.add_argument("--storage", required=True, help="예: 10Gi")
    p.add_argument("--key-file", required=True, help="SSH 공개키 파일 (.pub)")
    p.add_argument("--templates", default="~/gitops-manifests/tenant-template", help="틀 폴더")

    args = parser.parse_args(argv)
    try:
        values = build_values(args)
        objects = render(Path(args.templates).expanduser(), values)
    except InputError as error:
        sys.exit(f"입력 오류: {error}")
    yaml.safe_dump_all(objects, sys.stdout, sort_keys=False, allow_unicode=True)


if __name__ == "__main__":
    main()
