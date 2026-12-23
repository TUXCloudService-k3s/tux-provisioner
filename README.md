# tux-provisioner

TUX Cloud 부원에게 **SSH로 접속하는 개인 작업 환경과 저장 공간(PVC)** 을 1주 단위로 빌려주는 프로그램입니다.
CLI(`tuxpvc`)로 신청하면 main 서버가 승인·생성·만료를 자동으로 처리합니다.

```mermaid
flowchart LR
    PC["💻 <b>부원 PC</b><br/>tuxpvc"]
    WEB["🌐 <b>홈페이지</b><br/>/pvc"]

    subgraph MAIN["🖥️ main"]
        PROV["⚙️ <b>tux-provisioner</b>"]
    end

    subgraph K3S["☸️ K3s"]
        direction TB
        ENV["📦 <b>학생 환경</b>"]
        PVC[("💾 <b>Longhorn PVC</b>")]
        ENV --- PVC
    end

    PC -->|HTTPS| WEB
    WEB ==>|터널| PROV
    PROV --> K3S

    classDef client fill:#E3F2FD,stroke:#1E88E5,color:#0D47A1
    classDef web fill:#E8F5E9,stroke:#43A047,color:#1B5E20
    classDef prov fill:#FFF3E0,stroke:#FB8C00,color:#7A3E00
    classDef k8s fill:#EDE7F6,stroke:#7E57C2,color:#4527A0

    class PC client
    class WEB web
    class PROV prov
    class ENV,PVC k8s

    style MAIN fill:transparent,stroke:#FB8C00,stroke-dasharray:5 5
    style K3S fill:transparent,stroke:#7E57C2,stroke-dasharray:5 5
```

- 로그인은 **동아리 홈페이지 계정**(학번·비밀번호)을 그대로 씁니다.
- SSH 접속도 HTTPS로 오가므로 **학교 밖에서도** 쓸 수 있습니다.

---

## 1. 설치

Python 3.10 이상과 OpenSSH 클라이언트가 필요합니다. 다시 실행하면 최신 버전으로 업데이트됩니다.

```bash
# macOS · Linux · WSL
curl -fsSL https://tux.cbnu.ac.kr/pvc/install | sh
```
```powershell
# Windows PowerShell
irm https://tux.cbnu.ac.kr/pvc/install-windows | iex
```

## 2. 사용

설치 후 **터미널을 새로 열면** 어디서든 `tuxpvc`를 쓸 수 있습니다. `tuxpvc`만 입력하면 메뉴가 나오고, 아래 명령을 바로 써도 됩니다.

| 기능 | 명령 |
|---|---|
| 로그인 | `tuxpvc login` |
| 남은 용량 보기 | `tuxpvc capacity` |
| 신청 (OS·크기·공개키를 차례로 물어봄) | `tuxpvc request` |
| 내 신청 상태 | `tuxpvc status` |
| 내 환경에 접속 | `tuxpvc ssh` |
| 1주 연장 / 취소 | `tuxpvc extend` / `tuxpvc cancel` |

## 3. 파일 옮기기

`tuxpvc ssh`를 한 번 실행하면 접속 설정이 만들어지고, 그다음부터 `scp`·`sftp`로 파일을 주고받을 수 있습니다.

# macOS · Linux · WSL

```bash
# 올리기
scp -F ~/.config/tuxpvc/ssh_config ./data.csv tux-env:~/      
```
```bash
# 받기
scp -F ~/.config/tuxpvc/ssh_config tux-env:~/result.txt .     
```
# Windows PowerShell

```powershell
# 올리기
scp -F "$env:USERPROFILE\.config\tuxpvc\ssh_config" .\data.csv tux-env:~/     
```
```powershell
# 받기
scp -F "$env:USERPROFILE\.config\tuxpvc\ssh_config" tux-env:~/result.txt .    
```

### (선택) ssh 기본 설정에 등록하기

등록하면 `-F` 없이 짧게 쓸 수 있고, VS Code Remote-SSH의 접속 목록에 `tux-env`가 나타납니다.

- macOS · Linux · WSL: `tuxpvc ssh --print-config >> ~/.ssh/config`
- Windows: `tuxpvc ssh --print-config`의 출력을 복사해 `notepad "$env:USERPROFILE\.ssh\config"`로 연 파일 끝에 붙여 넣고 저장

```bash
ssh tux-env                       # 접속
scp ./data.csv tux-env:~/         # 올리기
scp tux-env:~/result.txt .        # 받기
rsync -avz ./project tux-env:~/   # 바뀐 파일만 동기화 (macOS · Linux · WSL)
```

환경을 새로 할당받으면 주소가 바뀝니다. `~/.ssh/config`에서 예전 `Host tux-jump`, `Host tux-env` 부분을 지우고 다시 등록하세요.

## 4. 규칙

- **승인:** 매주 월요일 09:00 자동 승인. 관리자가 바로 승인하거나 반려할 수도 있습니다
- **기간:** 1주. 만료 하루 전 메일이 오고, 만료되면 **환경과 자료가 바로 삭제**됩니다
- **연장:** 1주씩. 용량을 기다리는 사람이 있으면 연장할 수 없습니다
- **용량 부족:** 대기로 두었다가 다음 월요일에 먼저 할당합니다
- **한 사람에 하나**만 신청하거나 쓸 수 있습니다
- 관리자가 이미 할당된 볼륨을 회수할 수 있습니다
