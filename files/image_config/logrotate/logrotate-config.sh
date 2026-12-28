#!/bin/bash

template_dir=/usr/share/sonic/templates
db_args=()
# The stock template only uses the log partition size. Organization
# overrides can still use CONFIG_DB variables.
if [[ -f "$template_dir/rsyslog_organization.j2" ]]; then
    db_args+=(-d)
fi

sonic-cfggen "${db_args[@]}" -t "$template_dir/rsyslog.j2" \
    -a "{\"var_log_kb\":$(df -k /var/log | sed -n 2p | awk '{ print $2 }') }" \
    > /etc/logrotate.d/rsyslog
