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

## SSH 키 준비

환경에는 비밀번호 대신 SSH 키로 접속합니다. 신청하기 전에 내 PC에 키가 있어야 합니다.

| 파일 | 역할 |
|---|---|
| `id_ed25519.pub` (공개키) | 신청할 때 서버에 등록합니다. 공개되어도 괜찮습니다. |
| `id_ed25519` (개인키) | 접속할 때 내 PC에서 씁니다. **누구에게도 보내지 마세요.** |

### 1. 이미 있는지 확인

```bash
# macOS · Linux · WSL
ls ~/.ssh/*.pub
```

```powershell
# Windows PowerShell
dir "$env:USERPROFILE\.ssh\*.pub"
```

`id_ed25519.pub`이 나오면 새로 만들지 말고 그대로 쓰세요.

### 2. 없으면 생성

모든 운영체제에서 명령이 같습니다.

```bash
ssh-keygen -t ed25519
```

1. 저장 위치를 물으면 Enter를 눌러 기본 위치를 씁니다.
2. passphrase는 개인키를 보호하는 암호입니다. 입력해도 화면에 보이지 않으며, 쓰지 않으려면 Enter를 두 번 누릅니다.

`already exists. Overwrite (y/n)?`가 나오면 **`n`** 을 입력하고 기존 키를 쓰세요. 덮어쓰면 기존 키로 접속하던 곳에 접속할 수 없게 됩니다.

### 3. 신청할 때 선택

`tuxpvc request`를 실행하면 내 PC의 공개키 목록이 나옵니다. 사용할 키의 번호를 고르세요.

> [!IMPORTANT]
> - 서버에는 신청할 때 고른 공개키 하나만 등록됩니다. 나중에 키를 새로 만들어도 바뀌지 않습니다.
> - Windows PowerShell과 WSL은 SSH 키를 따로 보관하므로, 신청한 쪽에서 접속하세요. 다른 쪽에서도 접속하려면 신청할 때 고른 키의 개인키를 그쪽 `.ssh` 폴더로 복사한 뒤 `tuxpvc ssh --identity 개인키경로`로 접속하세요.
> - 키가 기본 위치에 없거나 기본 이름이 아니면 `tuxpvc ssh --identity 개인키경로`로 접속하세요.
> `Permission denied (publickey)` 오류가 나면 신청할 때 고른 키로 접속하고 있는지 먼저 확인하세요.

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
> 환경을 새로 할당받으면 주소와 서버 키가 바뀝니다. ssh 기본 설정에 등록했다면 `~/.ssh/config`에서 예전 `Host tux-jump`, `Host tux-env` 부분을 지우고 다시 등록하세요.
>
> `REMOTE HOST IDENTIFICATION HAS CHANGED` 경고가 나오면 CLI를 다시 설치하세요(설치 명령 그대로). 예전 CLI가 남긴 키는 `ssh-keygen -f ~/.ssh/known_hosts -R 'tux-학번'`으로 지웁니다.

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
