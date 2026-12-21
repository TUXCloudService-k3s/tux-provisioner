# tux-provisioner 이미지: PVC 신청 서버 + 프로비저닝 코드(provision.py) + 학생 공간 틀(templates/).
# 비밀값은 넣지 않는다 (공개 이미지). SMTP 비밀번호는 실행할 때 Secret이 넣는다.
FROM python:3.14-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY provision.py server.py service.py cluster.py members.py tuxpvc.py install.sh install.ps1 ./
COPY templates/ templates/

USER 10001
EXPOSE 8000
ENTRYPOINT ["python", "server.py"]
