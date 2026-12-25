FROM python:3.11-slim

COPY --chmod=0444 main.py /main.py
COPY --chmod=0444 goals.py /goals.py
USER 10001:10001
ENTRYPOINT ["python", "-I", "-S", "/main.py"]
