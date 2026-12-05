#!/usr/bin/env bash

# Render supervisord config from Jinja2 template. The template and its
# include only use optional build-time variables, never CONFIG_DB data, so
# do not pass -d: that would dump the whole ConfigDB on every container start.
sonic-cfggen -t /usr/share/sonic/templates/supervisord.conf.j2 > /etc/supervisor/conf.d/supervisord.conf

exec /usr/local/bin/supervisord
