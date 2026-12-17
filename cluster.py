"""클러스터에 하는 일 네 가지. 모두 기존 provision.py의 함수를 부른다."""
from functools import cache

from kubernetes.dynamic.exceptions import NotFoundError

import provision


class Cluster:
    def __init__(self):
        self.api = cache(provision.connect)   # 처음 쓸 때 한 번 연결한다

    def exists(self, user_id):
        namespaces = self.api().resources.get(api_version="v1", kind="Namespace")
        try:
            namespaces.get(name=f"u-dev-{provision.check_user_id(user_id)}")
        except NotFoundError:
            return False
        return True

    def create(self, row):
        values = provision.build_values(row["user_id"], row["os"], row["size"], row["storage"], row["public_key"])
        objects = provision.render(provision.TEMPLATES_DIR, values)
        provision.check_capacity(self.api(), objects)
        provision.create(self.api(), objects, values["SSH_PUBLIC_KEY"])

    def ready(self, user_id):
        """(준비됨?, 상태 글). Pod가 준비되었다는 것은 PV가 만들어져 붙었다는 뜻이다."""
        _, text, _ = provision.status(self.api(), user_id)
        return text == "준비됨", text

    def delete(self, user_id):
        """지우기를 시작한다. 이미 다 지워졌으면 True. tux-provisioner 표시가 없는 공간은 거절한다."""
        if not self.exists(user_id):
            return True
        name, space = provision.get_space(self.api(), user_id)
        if space.get("status", {}).get("phase") != "Terminating":
            provision.delete_space(self.api(), name, space["metadata"]["uid"])
        return False
