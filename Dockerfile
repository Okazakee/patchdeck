# syntax=docker/dockerfile:1.7
# PatchDeck: Python stdlib service + official Morphe Desktop CLI (Java 21).
# Morphe is downloaded at build time from its official GitHub release and is
# not vendored in this repository.

FROM python:3.12-slim-trixie AS tools
ARG MORPHE_CLI_VERSION=2.6.3
ARG MORPHE_CLI_SHA256=21f8c7a3f92a809d1d0f1927e6cd132eb3c0b5cc044341f55a3892ae90254628
ARG BUILD_TOOLS_URL=https://edgedl.me.gvt1.com/edgedl/android/repository/build-tools_r35_linux.zip
ARG APKSIGNER_SHA256=00ef9948f843fe395d2440ae3ef41405b8040a6d5d46493bd1902ac0ee6deae7
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl unzip ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /out \
 && curl -fsSL --retry 3 -o /tmp/morphe.jar \
      "https://github.com/MorpheApp/morphe-desktop/releases/download/v${MORPHE_CLI_VERSION}/morphe-desktop-${MORPHE_CLI_VERSION}-all.jar" \
 && echo "${MORPHE_CLI_SHA256}  /tmp/morphe.jar" | sha256sum -c - \
 && cp /tmp/morphe.jar /out/morphe-desktop.jar
RUN curl -fsSL --retry 3 -o /tmp/build-tools.zip "${BUILD_TOOLS_URL}" \
 && unzip -p /tmp/build-tools.zip android-15/lib/apksigner.jar > /out/apksigner.jar \
 && echo "${APKSIGNER_SHA256}  /out/apksigner.jar" | sha256sum -c - \
 && rm -f /tmp/build-tools.zip

FROM python:3.12-slim-trixie
ARG UID=1000
ARG GID=1000
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATCHDECK_DATA_DIR=/data \
    PATCHDECK_PORT=8080 \
    PATCHDECK_CLI_JAR=/opt/morphe/morphe-desktop.jar \
    PATCHDECK_APKSIGNER_JAR=/opt/morphe/apksigner.jar

RUN apt-get update \
 && apt-get install -y --no-install-recommends openjdk-21-jre-headless ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && (getent group "${GID}" >/dev/null || groupadd -g "${GID}" patchdeck) \
 && (getent passwd "${UID}" >/dev/null || useradd -u "${UID}" -g "${GID}" -d /data -s /usr/sbin/nologin patchdeck) \
 && mkdir -p /opt/morphe /data /app \
 && chown -R "${UID}:${GID}" /data

COPY --chmod=755 --from=tools /out/morphe-desktop.jar /opt/morphe/morphe-desktop.jar
COPY --chmod=755 --from=tools /out/apksigner.jar /opt/morphe/apksigner.jar
WORKDIR /app
COPY app /app/app
RUN chown -R "${UID}:${GID}" /app
USER ${UID}:${GID}
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=5)" || exit 1
ENTRYPOINT ["python", "-m", "app.main"]
