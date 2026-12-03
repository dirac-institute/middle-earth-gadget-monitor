FROM docker.io/library/debian:trixie-20261123-slim

# Apache with mod_auth_mellon, the SAML module. Debian packages mellon;
# Alpine and the httpd image don't. openssl makes a throwaway SP key when the
# real one isn't on shire (saml/entrypoint.sh).
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        apache2 libapache2-mod-auth-mellon openssl \
 && rm -rf /var/lib/apt/lists/*

COPY httpd.conf            /etc/gadget-saml/httpd.conf
COPY rules.conf            /etc/gadget-saml/rules.conf
COPY uw-idp-metadata.xml   /etc/gadget-saml/idp-metadata.xml
COPY entrypoint.sh         /usr/local/bin/gadget-saml-entrypoint.sh

ENTRYPOINT ["/usr/local/bin/gadget-saml-entrypoint.sh"]
CMD ["apache2", "-f", "/etc/gadget-saml/httpd.conf", "-DFOREGROUND"]
