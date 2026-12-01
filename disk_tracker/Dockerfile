FROM docker.io/library/python:3.13.15-slim-trixie

RUN apt-get update && apt-get install -y --no-install-recommends openssh-client && \
    rm -rf /var/lib/apt/lists/*

ARG SVC_UID
ARG SVC_GID
ARG SVC_USER

# ssh refuses to run for a uid it cannot resolve (as in collector/Dockerfile).
RUN (getent group ${SVC_GID} >/dev/null || groupadd -g ${SVC_GID} ${SVC_USER}) && \
    (getent passwd ${SVC_UID} >/dev/null || \
     useradd -u ${SVC_UID} -g ${SVC_GID} -M -d /tmp -s /usr/sbin/nologin ${SVC_USER})

COPY disk_tracker/*.py              /srv/disk_tracker/
COPY config/disk_tracker.toml       /srv/config/
COPY config/known_hosts             /srv/config/

# SQLite's sort spills go next to the databases (local disk), not the
# container's own filesystem.
ENV SQLITE_TMPDIR=/srv/work

CMD ["python3", "-u", "/srv/disk_tracker/tracker.py"]
