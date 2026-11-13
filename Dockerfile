# tux-provisioner 이미지: 웹 폼(app.py) + 프로비저닝 코드(provision.py) + 학생 공간 틀(templates/).
# 비밀값은 넣지 않는다 (공개 이미지). 관리자 비밀번호는 실행할 때 Secret이, API 토큰은 쿠버네티스가 넣는다.
FROM python:3.14-slim

# PYTHONDONTWRITEBYTECODE: 실행 중에 .pyc 파일을 쓰지 않는다 (파일 시스템을 읽기 전용으로 둘 수 있게)
# PYTHONUNBUFFERED: 출력을 모아 두지 않고 바로 내보낸다 (kubectl logs에 바로 보이게)
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

WORKDIR /app

# 라이브러리를 먼저 설치한다. 코드만 바뀐 빌드에서는 이 층을 다시 만들지 않는다 (빌드 캐시).
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY provision.py app.py ./
COPY templates/ templates/

# root가 아닌 계정으로 실행한다. 이름이 아니라 번호로 적어야 쿠버네티스가 runAsNonRoot를 확인할 수 있다.
USER 10001

EXPOSE 8000

# 0.0.0.0: Pod 밖(Service)에서 오는 연결을 받는다. 8000: Service가 넘겨주는 포트
ENTRYPOINT ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
