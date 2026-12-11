FROM docker.io/library/httpd:2.4.71-alpine3.24

COPY httpd.conf    /usr/local/apache2/conf/httpd.conf
COPY entrypoint.sh /usr/local/bin/gadget-router-entrypoint.sh

ENTRYPOINT ["/usr/local/bin/gadget-router-entrypoint.sh"]
CMD ["httpd", "-DFOREGROUND"]
