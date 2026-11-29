# Minimal workload image for real kind load tests.
# Runs as the numeric nobody user (65534) to match the loadgen Job
# securityContext; the entrypoint is `sleep <duration>; echo LOADGEN_DONE`.
FROM docker.m.daocloud.io/library/busybox:1.36
RUN adduser -D -H -u 65534 nobody 2>/dev/null || true
USER 65534:65534
CMD ["sh"]