#!/bin/sh
# TUX Cloud CLI 설치 (macOS, Linux, WSL). 사용법:
#   curl -fsSL __TUXPVC_URL__/install.sh | sh
# 다시 실행하면 최신 버전으로 바뀐다. 설치 위치: ~/.local/share/tuxpvc, 실행 명령: ~/.local/bin/tuxpvc
set -eu

BASE="${TUXPVC_URL:-__TUXPVC_URL__}"
APP="$HOME/.local/share/tuxpvc"
BIN="$HOME/.local/bin"

# Python 3.10 이상을 찾는다
PY=""
for name in python3 python; do
  if command -v "$name" >/dev/null 2>&1 && "$name" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    PY=$(command -v "$name")
    break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.10 이상이 필요합니다. 설치한 뒤 다시 실행하세요." >&2
  exit 1
fi
command -v ssh >/dev/null 2>&1 || echo "참고: ssh 프로그램이 없습니다. 환경에 접속하려면 OpenSSH 클라이언트를 설치하세요." >&2

mkdir -p "$APP" "$BIN"
curl -fsSL "$BASE/tuxpvc.py" -o "$APP/tuxpvc.py.new"
"$PY" -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$APP/tuxpvc.py.new"  # 덜 받은 파일 거르기
mv "$APP/tuxpvc.py.new" "$APP/tuxpvc.py"

# 실행 명령. 설치할 때 찾은 Python으로 실행한다
cat > "$BIN/tuxpvc" <<WRAP
#!/bin/sh
TUXPVC_URL="\${TUXPVC_URL:-$BASE}" exec "$PY" "$APP/tuxpvc.py" "\$@"
WRAP
chmod 755 "$BIN/tuxpvc"

echo "설치했습니다: $BIN/tuxpvc"
case ":$PATH:" in
  *":$BIN:"*) echo "이제 tuxpvc 를 실행하세요." ;;
  *) echo "tuxpvc 명령을 쓰려면 셸 설정 파일(~/.bashrc 또는 ~/.zshrc)에 다음 줄을 넣고 터미널을 다시 여세요:"
     echo '  export PATH="$HOME/.local/bin:$PATH"'
     echo "지금 바로 쓰려면: $BIN/tuxpvc" ;;
esac
