FROM python:3.11-slim
COPY --chmod=0444 model.py config.json /
USER 10001:10001
ENTRYPOINT ["python", "-I", "-S", "/model.py"]
