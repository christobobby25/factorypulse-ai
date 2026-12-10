#!/bin/sh
# Writes the DNS resolver nginx uses to re-resolve FP_API_UPSTREAM at run time (nginx.conf.template). Without it,
# nginx resolves the upstream once at start-up and keeps a dead address when the API is replaced (a Compose
# rebuild, a new Container Apps revision or replica). Taken from /etc/resolv.conf unless FP_DNS_RESOLVER is set.
set -eu
resolver="${FP_DNS_RESOLVER:-$(awk '/^nameserver/ { print $2; exit }' /etc/resolv.conf)}"
case "$resolver" in
  ""|*[!0-9a-fA-F.:]*) echo "fp-resolver: no usable nameserver ('$resolver')" >&2; exit 1 ;;
  *:*) resolver="[$resolver]" ;;  # IPv6 literal
esac
echo "resolver $resolver valid=10s;" > /etc/nginx/fp-resolver.conf
echo "fp-resolver: $resolver"
