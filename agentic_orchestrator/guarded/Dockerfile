FROM python:3.11-slim
COPY --chmod=0444 guard.py client.py /
RUN mkdir /ledger /run/actions /run/assurance \
    && chown 10001:10001 /ledger /run/actions /run/assurance \
    && chmod 0700 /ledger /run/actions /run/assurance
USER 10001:10001
ENTRYPOINT ["python", "-I", "-S", "/guard.py"]
CMD ["/guard/guard.json", "/ledger"]
