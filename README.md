# tux-provisioner

tux-cloud의 프로비저닝 서비스다. 사용자 신청을 받아 사용자 공간(Namespace `u-dev-<학번>`)과 사용자 환경(SSH 컨테이너 + 볼륨)을 쿠버네티스 API로 만든다.

## 파일

| 파일 | 내용 |
|---|---|
| `provision.py` | 프로비저닝 코드와 운영 명령 `render`·`create`·`delete`·`status` |
| `app.py` | 웹 폼(FastAPI): 신청, 상태 조회, 관리자 승인·거절. `provision.py`의 함수를 부른다 |
| `templates/tenant.yaml` | 사용자 공간 틀: Namespace, LimitRange, ServiceAccount, NetworkPolicy |
| `templates/workspace.yaml` | 사용자 환경 틀: Service `ssh`, StatefulSet `workspace` |
| `test_provision.py`, `test_app.py` | 자체 확인. 클러스터 없이 돈다 |
| `Dockerfile`, `.github/workflows/image.yml` | 이미지 설계도와 빌드 workflow |

## 운영 명령

클러스터 신원 파일(`KUBECONFIG` 또는 `~/.kube/config`)이 있는 곳에서 실행한다.

```bash
python provision.py render --id test --os ubuntu-26.04 --size small --storage 10 --key-file key.pub
python provision.py create --id test --os ubuntu-26.04 --size small --storage 10 --key-file key.pub
python provision.py status --id test
python provision.py delete --id test
```

- `render`: 값을 채운 결과를 출력만 한다. 클러스터에 보내지 않는다.
- `create`: 이미 있는 학번이면 거절한다. 도중에 실패하면 만든 것을 되돌린다.
- `delete`: 컨테이너와 볼륨의 자료가 모두 사라지고 되살릴 수 없다.

## 웹 폼

| 주소 | 내용 |
|---|---|
| `/` | 신청 화면 |
| `/requests/<신청 번호>` | 신청 상태와 접속 명령 |
| `/admin` | 관리자 화면: 대기 목록, 승인, 거절 (HTTP Basic, 계정 `admin`) |
| `/healthz` | 준비 상태 확인 |

환경 변수: `TUX_DB`(신청을 담는 SQLite 파일 경로), `ADMIN_PASSWORD`(관리자 비밀번호. 비어 있으면 아무도 들어오지 못한다).

## 자체 확인

```bash
pip install -r requirements.txt
python test_provision.py
pip install httpx
python test_app.py
```

- `httpx`는 `test_app.py`에만 필요해서 `requirements.txt`에 넣지 않았다.

## 빌드와 배포

`main`에 push하면 workflow가 이미지를 만들고, 이미지 안에서 `test_provision.py`를 돌린 뒤 `ghcr.io/tuxcloudservice-k3s/tux-provisioner:<커밋 번호>`로 올린다.
새 이미지를 쓰려면 `gitops-manifests/base/provisioner.yaml`의 커밋 번호를 바꾸고 적용한다.

## 주의

- 틀(`templates/`)은 그대로 `kubectl apply` 하지 않는다. `provision.py`가 값을 채워 보낸다.
- 이미지는 공개된다. 비밀값을 코드와 이미지에 넣지 않는다.
- 실제 학번을 코드, 커밋 메시지에 남기지 않는다. 시험 값은 `test`.

## 관련 문서

구축 과정과 결정은 문서 저장소 `tux-cloud-docs`의 `build/u3-tenant-model/`, `build/u5-user-environment/`, `build/u6-provisioning-service/`에 있다.
