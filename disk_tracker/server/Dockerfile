# The walker server (server.py), run on the file server by root (README.md,
# "Disk tracker", "Walker server"). Rocky 9 like shire: its python3 is the
# 3.9 the walker is written for, and sssd-client resolves user and group
# names through the host's sssd, whose socket compose.yaml mounts.
FROM docker.io/rockylinux/rockylinux:9.6

RUN dnf install -y --setopt=install_weak_deps=False python3 sssd-client util-linux && \
    dnf clean all

COPY walker.py server/server.py /srv/

CMD ["python3", "-I", "-u", "/srv/server.py"]
