# tux-provisioner

TUX Cloud에서 부원에게 **SSH로 접속하는 개인 작업 환경 + 저장 공간(PVC)** 을 1주 단위로 빌려주는 프로그램입니다.
웹 화면 없이 CLI(`tuxpvc`)로 신청하고, main의 서버가 승인·생성·만료를 자동으로 처리합니다.

```
부원 PC (tuxpvc) ──HTTPS──▶ 홈페이지 /pvc ══터널══▶ main: tux-provisioner ──▶ K3s (학생 환경 + Longhorn PVC)
```

- 로그인은 **동아리 홈페이지 계정**(학번·비밀번호)을 그대로 씁니다.
- SSH 접속도 같은 HTTPS 주소로 오가므로 **학교 밖에서도, 포트포워딩 없이** 됩니다.

---

## 사용 방법

### 1. 설치 (Python 3.10 이상, OpenSSH 클라이언트 필요)

```bash
# macOS · Linux · WSL
curl -fsSL https://tux.cbnu.ac.kr/pvc/install | sh          
```
```powershell
# Windows PowerShell
irm https://tux.cbnu.ac.kr/pvc/install-windows | iex        
```
재설치하면 최신 버전으로 업데이트됩니다.

### 2. 사용

설치한 위치에서 `tuxpvc`를 입력해 실행합니다.

| 기능 | 콘솔 명령 |
|---|---|
| 로그인 | `tuxpvc login` |
| 남은 용량 보기 | `tuxpvc capacity` |
| 신청 (OS·크기·공개키를 차례로 물어봄) | `tuxpvc request` |
| 내 신청 상태 | `tuxpvc status` |
| 내 환경에 접속 | `tuxpvc ssh` |
| 1주 연장 / 취소 | `tuxpvc extend` / `tuxpvc cancel` |

### 3. 파일 옮기기

`tuxpvc ssh`를 1번 이상 실행한 후 `scp`·`sftp`·`rsync`를 사용하여 할당받은 storage 내부로 파일을 송수신할 수 있습니다.

```bash
# 올리기
scp -F ~/.config/tuxpvc/ssh_config ./data.csv tux-env:~/      
```
```bash
# 받기
scp -F ~/.config/tuxpvc/ssh_config tux-env:~/result.txt .     
```
```bash
# 등록하면 -F 없이, VS Code Remote-SSH로도 접속 가능
tuxpvc ssh --print-config >> ~/.ssh/config                     
```

### 4. 규칙

- **승인:** 매주 월요일 09:00에 자동 승인 (관리자는 언제든 바로 승인 가능)
- **기간:** 1주. 만료 하루 전 메일이 오고, 만료되면 **환경과 자료가 바로 삭제**됩니다
- **연장:** 1주씩 연장. 큐에 사람이 있으면 연장할 수 없습니다
- **용량 부족:** 큐에 두었다가 다음 월요일에 먼저 할당합니다
- **한 사람에 하나**만 신청하거나 쓸 수 있습니다

---

## 운영
AI 에이전트를 이용한 자동화 체계를 설계 중입니다.

### 배포

이미지는 GitHub Actions가 만들고, `gitops-manifests/base/provisioner.yaml`에서 이미지 번호와 아래 환경 변수를 정합니다. `replicas: 1`을 유지하세요.

| 환경 변수 | 뜻 |
|---|---|
| `TUX_SITE_URL` | 로그인을 확인할 홈페이지 주소 (`https://tux.cbnu.ac.kr`) |
| `TUX_BASE_PATH` | 서비스 경로 (`/pvc`) |
| `TUX_CAPACITY_GIB` | 빌려줄 수 있는 전체 용량 |
| `TUX_ADMINS` | 추가 관리자 학번, 쉼표로 구분 |
| `TUX_SMTP_HOST`, `TUX_SMTP_USER`, `TUX_SMTP_PASSWORD`, `TUX_MAIL_FROM` | 메일 발송 (Gmail은 587, 앱 비밀번호) |

실제 학번과 비밀번호는 Git에 넣지 말고 main에서 직접 만듭니다.

```bash
kubectl -n tux-dev create configmap tux-provisioner-admins --from-literal=admins=<학번,학번>
read -rs PW && kubectl -n tux-dev create secret generic tux-pvc-smtp --from-literal=password="${PW// /}"; unset PW
kubectl -n tux-dev rollout restart deploy/tux-provisioner          # 값을 바꾼 뒤에는 재시작
kubectl -n tux-dev exec deploy/tux-provisioner -- python server.py test-mail 내주소@example.com
```

```yaml
- name: TUX_ADMINS
  valueFrom: { configMapKeyRef: { name: tux-provisioner-admins, key: admins, optional: true } }
- name: TUX_SMTP_PASSWORD
  valueFrom: { secretKeyRef: { name: tux-pvc-smtp, key: password } }
```

### 홈페이지 서버

main이 홈페이지 서버로 역방향 SSH 터널(`127.0.0.1:18080 → main:80`)을 열어 두고, nginx가 `/pvc/`를 그쪽으로 넘깁니다.
443 `server` 블록의 `location / {` 위에 넣습니다.

```nginx
location /pvc/ {
    proxy_pass http://127.0.0.1:18080;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_read_timeout 60s;
}
```

SSH 중계는 이 블록만으로 동작합니다. 학교 앞단 장비가 WebSocket을 막기 때문에, 모든 데이터를 일반 JSON 요청(base64)으로 주고받습니다.

### 개발

| 파일 | 내용 |
|---|---|
| `tuxpvc.py` | CLI (표준 라이브러리만 사용) |
| `install.sh`, `install.ps1` | CLI 설치 스크립트 (서버가 내려줌) |
| `server.py` | API, 로그인, SSH 중계, 메일, 작업 스레드 |
| `service.py` | 신청·승인·연장·만료 규칙 (SQLite) |
| `members.py` | 홈페이지 로그인 연동 |
| `cluster.py`, `provision.py`, `templates/` | K3s에 환경을 만들고 지움 |
| `trial.py` | 홈페이지 없이 로컬에서 시험 (`python trial.py start --fake`) |

```bash
python test_provision.py && python test_service.py     # 클러스터 없이 도는 자체 확인
```
