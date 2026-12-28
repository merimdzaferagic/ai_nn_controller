FROM python:3.11-slim
COPY --chmod=0444 shadow_review.py /shadow_review.py
RUN mkdir /run/assurance && chown 10001:10001 /run/assurance && chmod 0700 /run/assurance
USER 10001:10001
ENTRYPOINT ["python", "-I", "-S", "/shadow_review.py", "/rules/rules.json", "/run/assurance/assurance.sock"]
