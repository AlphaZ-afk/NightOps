# Dedicated Linux Tirion worker. No credential or repository data in the build context.
FROM python:3.13-slim AS release

ADD --checksum=sha256:1f6485f557e6669a2d766d57c0500490cc8fe2ecbd40a606ba7b7773d5b0529e https://github.com/tirioncode/tirion/releases/download/v0.5.0.983/tirion-x86_64-unknown-linux-musl.tar.gz /tmp/tirion-release.tar.gz
RUN mkdir /tmp/tirion-release && tar -xzf /tmp/tirion-release.tar.gz -C /tmp/tirion-release \
    && test "$(find /tmp/tirion-release -type f -name tirion | wc -l)" -eq 1 \
    && install -m 0755 "$(find /tmp/tirion-release -type f -name tirion)" /usr/local/bin/tirion \
    && /usr/local/bin/tirion --version | grep -F '0.5.0.983+a793bae22837' \
    && rm -rf /tmp/tirion-release /tmp/tirion-release.tar.gz
FROM python:3.13-slim
LABEL org.nightops.tirion.archive-sha256="1f6485f557e6669a2d766d57c0500490cc8fe2ecbd40a606ba7b7773d5b0529e"
COPY --from=release /usr/local/bin/tirion /usr/local/bin/tirion
COPY tirion_container_worker.py /opt/nightops-worker.py
RUN install -d -m 0700 -o 65534 -g 65534 /nightops-work
USER 65534:65534
ENTRYPOINT ["python","-B","/opt/nightops-worker.py"]
