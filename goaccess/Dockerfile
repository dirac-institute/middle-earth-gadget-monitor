FROM docker.io/library/alpine:3.24.4

RUN apk add --no-cache goaccess=1.10.2-r0 bash curl jq coreutils tzdata

COPY reports.sh /usr/local/bin/reports.sh
# `podman exec gadget-monitor-goaccess rebuild <service>`
RUN ln -s reports.sh /usr/local/bin/rebuild

ENV TZ=UTC
CMD ["/usr/local/bin/reports.sh", "loop"]
