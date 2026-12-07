#!/bin/sh
set -e

mkdir -p /app/logs
chmod 1777 /app/logs

# Enable the TLS listener (443) only when certificates are actually present.
# ssl.conf.disabled is always in the image; copying it to ssl.conf makes nginx
# pick it up as an active config. Without certs, nginx stays HTTP-only.
if [ -f /etc/nginx/ssl/lavbench.crt ] && [ -f /etc/nginx/ssl/lavbench.key ]; then
  cp /etc/nginx/conf.d/ssl.conf.disabled /etc/nginx/conf.d/ssl.conf
  echo "nginx: TLS certificates found — 443 listener enabled"
fi

# Upload caps follow the backend's size settings (same names and defaults as backend/config),
# a little above each limit so the backend, not nginx, answers with the limit
sizes="MAX_NOTEBOOK_BYTES=16777216 NANOCOLAB_EXPORT_MAX_BYTES=20971520
  CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES=209715200 TASK_FILE_MAX_BYTES=10737418240
  HF_ZIP_MAX_BYTES=10737418240 EXECUTED_NOTEBOOK_MAX_BYTES=5242880 MAX_WORKER_REPORT_BYTES=524288
  MAX_WORKER_LOG_SHIP_BYTES=1048576 MAX_WORKER_AUTH_BODY_BYTES=8192"
for size in $sizes; do
  name=${size%%=*}
  eval "value=\${$name:-${size#*=}}"
  case "$value" in
    0*|*[!0-9]*) echo "nginx: $name must be a positive number of bytes, got '$value'" >&2; exit 1 ;;
  esac
  eval "$name=$value"
done
largest() { m=0; for v in "$@"; do [ "$v" -gt "$m" ] && m=$v; done; echo "$m"; }
mib=1048576
# The headroom gives the caps nginx had before at the default settings
export BODY_MAX_PARSE_NOTEBOOK=$((MAX_NOTEBOOK_BYTES + 4 * mib))
export BODY_MAX_SUBMIT_FILE=$((2 * NANOCOLAB_EXPORT_MAX_BYTES + 8 * mib))
admin=$(largest "$CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES" $((3 * MAX_NOTEBOOK_BYTES)))
export BODY_MAX_ADMIN_UPLOAD=$((admin + 56 * mib))
export BODY_MAX_TASK_DATA=$(($(largest "$TASK_FILE_MAX_BYTES" "$HF_ZIP_MAX_BYTES") + 1024 * mib))
worker=$(largest "$EXECUTED_NOTEBOOK_MAX_BYTES" "$MAX_WORKER_REPORT_BYTES" \
  "$MAX_WORKER_LOG_SHIP_BYTES" "$MAX_WORKER_AUTH_BODY_BYTES")
export BODY_MAX_WORKER=$((worker + 95 * mib))
envsubst '${BODY_MAX_PARSE_NOTEBOOK} ${BODY_MAX_SUBMIT_FILE} ${BODY_MAX_ADMIN_UPLOAD} ${BODY_MAX_TASK_DATA} ${BODY_MAX_WORKER}' \
  < /etc/nginx/templates/lavbench-site.conf.template > /etc/nginx/lavbench-site.conf

# One worker per CPU of the container's quota; "auto" would count every CPU of the host
workers="${NGINX_WORKER_PROCESSES:-auto}"
case "$workers" in
  auto|[1-9]|[1-9][0-9]) ;;
  *) echo "nginx: NGINX_WORKER_PROCESSES must be auto or 1-99, got '$workers'" >&2; exit 1 ;;
esac

exec nginx -g "daemon off; worker_processes $workers;"