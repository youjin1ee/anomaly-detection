# syntax=docker/dockerfile:1
# Multi-arch: docker buildx build --platform linux/amd64,linux/arm64 -t anomaly-detection-sidecar .
FROM python:3.12-slim AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PIP_NO_CACHE_DIR=1
# Static musl uv: the glibc wheel from pip segfaults under qemu-user (amd64 cross build on arm64).
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv
WORKDIR /app
# Dependencies first, so source changes do not reinstall them.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# awsrcf-nab, a member of the default ensemble, runs in a Java child process (sidecar/awsrcf).
# jammy keeps the glibc of the jlink runtime below the one of the final image. The jars come
# from Maven Central and are checked against pinned hashes. Only java.base is linked.
# The tag is exact so that THIRD_PARTY_NOTICES.md can name the matching Java source archive.
FROM eclipse-temurin:21.0.13.1_2-jdk-jammy AS awsrcf
WORKDIR /awsrcf
COPY <<'LIST' /awsrcf/jars.txt
software/amazon/randomcutforest/randomcutforest-core/4.4.0/randomcutforest-core-4.4.0.jar 2e851c82add6d4bcdd13e5cd85fdd091b8a28185fe104775761e8ff6606fd51b
software/amazon/randomcutforest/randomcutforest-parkservices/4.4.0/randomcutforest-parkservices-4.4.0.jar f6d0c91177536063bd2c66825acec8431972d11895628c8f8b65d18edf6cae01
com/fasterxml/jackson/core/jackson-annotations/2.18.13/jackson-annotations-2.18.13.jar 1b074c3c1fce65e33fe9adad65a26eb7f81ecdf6b1460c83575ef45b70a11f6f
com/fasterxml/jackson/core/jackson-core/2.18.13/jackson-core-2.18.13.jar 7bc8383608fcda9869e139d920470dd7cbf486dfb76221f7421a409e2e30d2ec
com/fasterxml/jackson/core/jackson-databind/2.18.13/jackson-databind-2.18.13.jar 86711e5ca22a07118ef281b0766232017965a6588b0eec1280fbcab9e9401219
LIST
RUN set -eu; mkdir jars; \
    while read -r path sha; do \
      curl -fsSL -o "jars/${path##*/}" "https://repo1.maven.org/maven2/$path"; \
      echo "$sha  jars/${path##*/}" | sha256sum -c -; \
    done < jars.txt
# License texts that jlink and the jars leave out. The Random Cut Forest jars carry none, so they
# come from the upstream 4.4.0-java tag (commit 1ab2a3c1).
RUN set -eu; mkdir -p /licenses/random-cut-forest /licenses/java-runtime; \
    cp /opt/java/openjdk/NOTICE /opt/java/openjdk/release /licenses/java-runtime/; \
    while read -r file sha; do \
      curl -fsSL -o "/licenses/random-cut-forest/$file" \
        "https://raw.githubusercontent.com/aws/random-cut-forest-by-aws/1ab2a3c1bcbfdb9f08ac4021d2e7931742adb3ac/$file"; \
      echo "$sha  /licenses/random-cut-forest/$file" | sha256sum -c -; \
    done <<'SUMS'
LICENSE cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30
NOTICE 43369c2386fa15a1d6d7aa2142b478ec3cd274e074ea1a5661a3039ef1392250
SUMS
COPY scripts/build-awsrcf-bridge.sh /src/scripts/build-awsrcf-bridge.sh
COPY sidecar/awsrcf /src/sidecar/awsrcf
RUN sh /src/scripts/build-awsrcf-bridge.sh /awsrcf/jars \
 && jlink --add-modules java.base --strip-debug --no-man-pages --no-header-files \
      --compress=zip-6 --output /opt/jre

FROM python:3.12-slim
# The expression covers what this file adds. LicenseRef-Debian-base stands for the packages of the
# base image, see /usr/share/doc/*/copyright. GHCR shows at most 256 characters of it.
LABEL org.opencontainers.image.source="https://github.com/youjin1ee/anomaly-detection-sidecar" \
      org.opencontainers.image.description="Anomaly detection sidecar for Prometheus-compatible metric stores" \
      org.opencontainers.image.licenses="Apache-2.0 AND MIT AND BSD-2-Clause AND BSD-3-Clause AND 0BSD AND Zlib AND CC0-1.0 AND MPL-2.0 AND PSF-2.0 AND BSD-3-Clause-Open-MPI AND GPL-2.0-only WITH Classpath-exception-2.0 AND GPL-3.0-or-later WITH GCC-exception-3.1 AND LicenseRef-Debian-base"
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /app/.venv /app/.venv
COPY --from=awsrcf /awsrcf/jars /opt/awsrcf/jars
COPY --from=awsrcf /opt/jre /opt/awsrcf/jre
COPY --from=awsrcf /licenses /licenses
COPY LICENSE THIRD_PARTY_NOTICES.md /licenses/
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 \
    ANOMALY_AWSRCF_HOME=/opt/awsrcf/jars ANOMALY_AWSRCF_JAVA=/opt/awsrcf/jre/bin/java \
    ANOMALY_AWSRCF_JAVA_OPTS="-Xmx512m -XX:+UseSerialGC"
USER 10001
EXPOSE 8080
ENTRYPOINT ["anomaly-detection"]
CMD ["run", "--config", "/etc/anomaly-detection/config.yaml"]
