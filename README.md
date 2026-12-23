# tux-provisioner

tux-provisioner는 TUX Cloud 부원에게 SSH로 접속하는 개인 작업 환경과 저장 공간을 1주 단위로 할당하는 프로그램입니다.

작업 환경은 K3s 클러스터에 생성되며, 저장 공간은 Longhorn 기반 PVC(PersistentVolumeClaim)로 제공됩니다. CLI(`tuxpvc`)로 신청하면 승인·생성·만료가 자동으로 처리됩니다.

```bash
tuxpvc login      # 동아리 홈페이지 계정으로 로그인
tuxpvc request    # OS·크기·공개키를 골라 신청
tuxpvc status     # 승인 확인
tuxpvc ssh        # 접속, 학교 밖에서도 가능
```

> [!WARNING]
> 1주가 지나 만료되면 **환경과 자료가 바로 삭제**됩니다. 필요한 파일은 미리 [옮겨 두세요](#파일-옮기기).

## 설치

Python 3.10 이상과 OpenSSH 클라이언트가 필요합니다. 설치 후 터미널을 새로 여세요. 업데이트할 때도 같은 명령을 씁니다.

```bash
# macOS · Linux · WSL
curl -fsSL https://tux.cbnu.ac.kr/pvc/install | sh
```

```powershell
# Windows PowerShell
irm https://tux.cbnu.ac.kr/pvc/install-windows | iex
```

## 그 밖의 명령

```bash
tuxpvc            # 메뉴 열기
tuxpvc capacity   # 남은 용량 보기
tuxpvc extend     # 1주 연장
tuxpvc cancel     # 취소
```

## 파일 옮기기

`tuxpvc ssh`를 한 번 실행한 뒤부터 `scp`·`sftp`로 파일을 주고받을 수 있습니다.

<details>
<summary><b>macOS · Linux · WSL</b></summary>

```bash
# 올리기
scp -F ~/.config/tuxpvc/ssh_config ./data.csv tux-env:~/
```

```bash
# 받기
scp -F ~/.config/tuxpvc/ssh_config tux-env:~/result.txt .
```

</details>

<details>
<summary><b>Windows PowerShell</b></summary>

```powershell
# 올리기
scp -F "$env:USERPROFILE\.config\tuxpvc\ssh_config" .\data.csv tux-env:~/
```

```powershell
# 받기
scp -F "$env:USERPROFILE\.config\tuxpvc\ssh_config" tux-env:~/result.txt .
```

</details>

<details>
<summary><b>-F 없이 짧게 쓰기 · VS Code 연결 (선택)</b></summary>

등록하면 `-F` 없이 짧게 쓸 수 있고, VS Code Remote-SSH의 접속 목록에 `tux-env`가 나타납니다.

- **macOS · Linux · WSL:** `tuxpvc ssh --print-config >> ~/.ssh/config`
- **Windows:** `tuxpvc ssh --print-config`의 출력을 복사해 `notepad "$env:USERPROFILE\.ssh\config"`로 연 파일 끝에 붙여 넣고 저장

```bash
ssh tux-env                       # 접속
scp ./data.csv tux-env:~/         # 올리기
scp tux-env:~/result.txt .        # 받기
rsync -avz ./project tux-env:~/   # 바뀐 파일만 동기화 (macOS · Linux · WSL)
```

</details>

> [!NOTE]
> 환경을 새로 할당받으면 주소가 바뀝니다. ssh 기본 설정에 등록했다면 `~/.ssh/config`에서 예전 `Host tux-jump`, `Host tux-env` 부분을 지우고 다시 등록하세요.

## 이용 규칙

- **한 사람에 하나**만 신청하거나 쓸 수 있습니다.
- 신청은 **매주 월요일 09:00**에 자동 승인됩니다. 관리자가 바로 승인하거나 반려할 수도 있습니다.
- 용량이 부족하면 대기로 두었다가 다음 월요일에 먼저 할당합니다.
- 만료 하루 전에 메일이 옵니다.
- 1주씩 연장할 수 있습니다. 단, 용량을 기다리는 사람이 있으면 연장할 수 없습니다.
- 관리자가 이미 할당된 볼륨을 회수할 수 있습니다.

## 동작 구조

`부원 PC` → HTTPS → `홈페이지 /pvc` → 터널 → `main 서버 tux-provisioner` → `K3s 학생 환경 + Longhorn PVC`

승인·생성·만료는 main 서버가 자동으로 처리합니다. SSH 접속도 HTTPS로 오갑니다.
