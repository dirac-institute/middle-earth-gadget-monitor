FROM docker.io/grafana/grafana:13.2.7

# Datasource, dashboard provider, and dashboards are baked in so a deploy is
# fully described by the repo. grafana.db (users, UI-saved dashboards) lives
# on /local and is backed up to shire.

# The VictoriaLogs datasource for the Logs organization (README.md, "Logs").
# Installed outside /var/lib/grafana, which is the host's directory at run
# time; the entrypoint copies it there.
ARG VL_PLUGIN_VERSION=0.34.0
USER root
# jq: the entrypoint reads Grafana's API answers with it (access lists).
RUN apk add --no-cache jq
RUN mkdir /usr/share/grafana/gadget-plugins && \
    grafana cli --pluginsDir /usr/share/grafana/gadget-plugins \
        plugins install victoriametrics-logs-datasource ${VL_PLUGIN_VERSION} && \
    chmod -R a+rX /usr/share/grafana/gadget-plugins
USER grafana

COPY provisioning/ /etc/grafana/provisioning/
COPY dashboards/       /etc/grafana/dashboards/
COPY dashboards-admin/ /etc/grafana/dashboards-admin/
COPY entrypoint.sh /usr/local/bin/gadget-grafana-entrypoint.sh

ENTRYPOINT ["/usr/local/bin/gadget-grafana-entrypoint.sh"]
