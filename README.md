# TUX Cloud PVC 신청

사용자는 CLI로 신청하고, main의 서버가 월요일마다 승인해 SSH 환경과 PVC를 만든다. 웹 화면은 없다.

## 파일

| 파일 | 도는 곳 | 내용 |
|---|---|---|
| `tuxpvc.py` | 사용자·관리자 PC | CLI. Python 3.10 이상, 설치할 라이브러리 없음 |
| `install.sh`, `install.ps1` | 사용자·관리자 PC | CLI 설치 스크립트. PVC 서버가 내려준다 |
| `server.py` | main | JSON API, 로그인, 이메일, 작업자 |
| `service.py` | main | 신청·승인·예약·연장·만료 규칙과 SQLite |
| `cluster.py` | main | `provision.py`를 불러 만들고 지운다 |
| `members.py` | main | 본인인증. 동아리 홈페이지의 로그인 API로 확인한다 |
| `trial.py` | main | 홈페이지 없이 시험하는 도구 |
| `test_service.py` | 개발 PC | 자체 확인. 클러스터 없이 돈다 |

## 기존 저장소에 적용

1. 이 폴더의 파일을 `tux-provisioner`에 넣는다. `Dockerfile`, `requirements.txt`, `README.md`는 덮어쓴다.
2. `app.py`, `test_app.py`를 지운다. 먼저 만든 메뉴형 `cli.py`도 필요 없다.
3. `provision.py`, `test_provision.py`, `templates/`는 그대로 둔다.
4. `pip install -r requirements.txt` 뒤 `python test_provision.py`와 `python test_service.py`를 돌린다.

## 배포 (`gitops-manifests/base/provisioner.yaml`)

포트, `/healthz`, 볼륨, ServiceAccount는 그대로 쓴다. `replicas: 1`도 유지한다 (작업자가 하나여야 한다).
`ADMIN_PASSWORD`를 지우고 `env`에 아래를 더한 뒤, 이미지의 커밋 번호를 바꾼다.

```yaml
- { name: TUX_CAPACITY_GIB, value: "70" }
- { name: TUX_BASE_PATH, value: "/pvc" }     # https://tux.cbnu.ac.kr/pvc
- { name: TUX_SITE_URL, value: "https://tux.cbnu.ac.kr" }   # 로그인 확인
- { name: TUX_ADMINS, value: "2022078019" }   # 홈페이지 ADMIN 말고 더할 PVC 관리자 학번, 쉼표로 구분
- { name: TUX_SMTP_HOST, value: "smtp.gmail.com" }
- { name: TUX_MAIL_FROM, value: "tux@example.com" }
- { name: TUX_SMTP_USER, value: "tux@example.com" }
- name: TUX_SMTP_PASSWORD
  valueFrom: { secretKeyRef: { name: tux-pvc-smtp, key: password } }
```

Secret은 Git에 넣지 않고 main에서 만든다. 공간 이름은 tux-provisioner가 있는 곳으로 바꾼다.

```bash
read -rs PW && kubectl -n tux-dev create secret generic tux-pvc-smtp --from-literal=password="$PW"; unset PW
kubectl -n tux-dev exec deploy/tux-provisioner -- python server.py test-mail 내주소@example.com
```

홈페이지 서버의 nginx에는 443 `server` 블록의 `location / {` 위에 아래를 더한다. 주소 끝에 `/`를 붙이지 않는다.

```nginx
location /pvc/ {
    proxy_pass http://<홈페이지 서버에서 보이는 main의 주소>;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_read_timeout 60s;
}
```

SMTP는 587 포트의 STARTTLS를 쓴다. 웹사이트의 HTTPS 주소 중 `/pvc/`로 시작하는 요청을 경로를 유지한 채
이 서비스로 넘긴다. 로그인 비밀번호가 지나가므로 바깥 주소는 반드시 HTTPS여야 한다.

## 부원 PC에 설치

PVC 서버가 CLI와 설치 스크립트를 로그인 없이 내려준다. 서버와 CLI 버전이 늘 같다. 다시 실행하면 업데이트된다.

```bash
curl -fsSL https://tux.cbnu.ac.kr/pvc/install | sh            # macOS, Linux, WSL
```
```powershell
irm https://tux.cbnu.ac.kr/pvc/install-windows | iex          # Windows PowerShell
```

설치하면 어디서나 `tuxpvc` 명령을 쓸 수 있다. 필요한 것: Python 3.10 이상, 접속하려면 ssh(OpenSSH 클라이언트).
스크립트를 먼저 읽어 보고 싶으면 주소를 브라우저로 열거나 `curl -fsSL .../install -o install.sh`로 받아 본 뒤 실행한다.
주소에 확장자가 없는 것은 홈페이지 nginx의 웹 방화벽(ModSecurity)이 `.sh` 같은 주소를 막기 때문이다.
스크립트에 들어가는 바깥 주소는 서버 설정 `TUX_PUBLIC_URL`(기본 `https://tux.cbnu.ac.kr/pvc`)이다.

## 명령

`python tuxpvc.py`만 실행하면 소개와 메뉴가 나오고, 번호로 고르면 된다. 관리자로 로그인하면 관리자 메뉴가 더해진다.
서버 주소의 기본값은 https://tux.cbnu.ac.kr/pvc 다. 바꾸려면 `--url`이나 환경 변수 `TUXPVC_URL`을 쓴다.

아래처럼 명령을 바로 쓸 수도 있다.

```bash
python tuxpvc.py login
python tuxpvc.py capacity
python tuxpvc.py request      # OS, 크기, 용량, 공개키를 차례로 묻는다
python tuxpvc.py status
python tuxpvc.py extend
python tuxpvc.py cancel

python tuxpvc.py admin list   # --all: 끝난 신청까지
python tuxpvc.py admin approve 3
python tuxpvc.py admin reject 3 --reason "용도를 적어 주세요"
python tuxpvc.py admin delete 3 --reason "용도 외 사용"   # 만든 볼륨 강제 삭제. 학번을 다시 입력받는다
```

## 어디서나 SSH 접속 (홈페이지 HTTPS 안으로 SSH 전달)

부원은 `python tuxpvc.py ssh`(메뉴: 내 환경에 SSH 접속)로 접속한다. 홈페이지 주소가 열리는 곳이면 어디서나 되고,
게이트웨이 포트포워딩이나 새 포트가 필요 없다.

```
부원 PC ssh ─ProxyCommand─ tuxpvc.py proxy ─HTTPS 443 /pvc/ssh/*─▶ 홈페이지 nginx ═터널═▶ PVC 서버 ─▶ jump host ─▶ 학생 환경
```

- 기본은 **HTTP 요청 방식**이다. `/ssh/open`으로 열고 `/ssh/<번호>/up`으로 보내고 `/ssh/<번호>/down`으로 받는다.
  모두 JSON + base64이고, 받을 것이 없으면 서버가 최대 15초 기다렸다 답한다. 보내는 연결과 받는 연결이 따로라 키 입력이 바로 나간다.
- 이렇게 한 이유: 학교 앞단 장비(`tux.cbnu.ac.kr` 공인 주소)가 WebSocket의 `Upgrade` 헤더를 빼고,
  홈페이지 웹 방화벽은 JSON이 아닌 요청 본문을 막는다. 이 방식은 `location /pvc/` 블록만으로 동작한다.
- WebSocket 방식(`/pvc/ssh`, `tuxpvc.py proxy --websocket`)도 남아 있다. 앞단 장비를 거치지 않는 곳에서만 쓴다.

- PVC 서버는 로그인했고 '사용 중'인 환경이 있는 회원에게만 중계를 열고, 한 사람 4개·전체 64개까지 받는다.
- 중계는 바이트만 넘긴다. SSH 암호화는 부원 PC와 학생 환경 사이에서 끝나므로 홈페이지 서버와 PVC 서버는 내용을 못 본다.
- 부원 PC에는 Python과 ssh 프로그램만 있으면 된다. `python tuxpvc.py ssh --print-config`는 VS Code Remote-SSH용 설정을 출력한다.

홈페이지 서버 nginx의 443 `server` 블록, `location /pvc/` 위에 더한다 (`=`가 붙어 순서와 상관없이 먼저 맞는다).

```nginx
location = /pvc/ssh {
    allow 10.0.0.0/8;      # 학교망만 허용 (키 교체 후 이 두 줄을 지움)
    deny all;
    proxy_pass http://127.0.0.1:18080;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_buffering off;
    proxy_read_timeout 300s;   # 서버가 30초마다 ping을 보내므로 쓰지 않는 동안에도 끊기지 않는다
    proxy_send_timeout 300s;
}
```

PVC 서버 환경 변수 `TUX_JUMP_INTERNAL`(기본 `jump-host.tux-dev.svc.cluster.local:22`)이 중계가 연결할 jump host다.

## 규칙

- 갱신일은 월요일 09:00 (한국 시간). 예약을 먼저, 그다음 일반 신청을 신청 순서대로 승인한다.
- 앞 신청이 남은 용량에 안 들어가면 예약으로 두고, 들어가는 다음 신청을 승인한다.
- 월요일 승인은 다음 월요일 09:00에, 관리자의 즉시 승인은 환경이 준비된 때부터 7일 뒤에 만료된다.
- 만료 하루 전에 이메일을 보내고, 만료되면 환경과 자료를 바로 지운다.
- 연장은 자료를 그대로 두고 7일 늘린다. 용량 예약이 하나라도 있으면 거절하고, 만료가 7일 넘게 남았으면 거절한다.
- 한 사람에 하나만 신청하거나 쓸 수 있다.
- 관리자가 강제 삭제하면 환경과 자료를 바로 지우고 신청을 '만료'로 바꾼다. 신청자는 곧바로 새로 신청할 수 있다.
  `kubectl`로 공간만 지우면 신청 DB는 '사용 중'으로 남아 만료 전까지 새 신청이 거절되므로, 강제 삭제를 쓴다.

## 홈페이지 없이 시험

`trial.py`가 127.0.0.1에만 열리는 임시 서버를 켠다. 사용법은 파일 맨 위에 있다. 운영 이미지에는 들어가지 않는다.

```bash
python trial.py start --fake   # 클러스터를 건드리지 않는 연습. 다른 명령에도 --fake를 붙인다
python trial.py start          # 진짜 클러스터에 u-dev-test, u-dev-test2를 만든다
```

`trial-data/`는 Git에 올리지 않는다 (`.gitignore`에 추가).
