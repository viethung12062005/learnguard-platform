# Pre-auth Basic Auth guard (Q-AUTH) until BE-08/BE-09 (JWT + RBAC) ship.
# Included at server level by nginx.fe.tls.conf and mounted to /etc/nginx/preauth-basic.inc by
# docker-compose.tls.yml (kept outside conf.d so nginx does not load it at http level).
# Localhost is exempt so on-VM smoke tests and container probes keep working; everyone else must
# present the htpasswd credentials. An empty htpasswd file denies everyone (fail-closed).
# /healthz sets `allow all; auth_basic off;` itself. MLOps locations (if any) keep their own realm.
satisfy any;
allow 127.0.0.1;
allow ::1;
deny all;
auth_basic "LearnGuard Pre-Auth";
auth_basic_user_file /etc/nginx/preauth.htpasswd;
