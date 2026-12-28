FROM python:3.11-slim
COPY --chmod=0444 server.py /server.py
RUN mkdir /run/twin && chown 10001:10001 /run/twin && chmod 0700 /run/twin
USER 10001:10001
ENTRYPOINT ["python", "-I", "-S", "/server.py", "/run/twin/twin.sock"]
