# Nginx site for the WhatsApp AI Receptionist.
# Install: /etc/nginx/sites-available/wa.fitconsultglobal.com (+ symlink in sites-enabled)
# Starts as HTTP only; `certbot --nginx -d wa.fitconsultglobal.com` adds HTTPS + redirect.
# Meta requires HTTPS with a valid certificate for the webhook URL.
server {
    listen 80;
    listen [::]:80;
    server_name wa.fitconsultglobal.com;

    client_max_body_size 2m;

    # Only these paths exist; everything else is answered with 404 by nginx.
    location = /webhook { proxy_pass http://127.0.0.1:3020; include /etc/nginx/proxy_params; }
    location = /health  { proxy_pass http://127.0.0.1:3020; include /etc/nginx/proxy_params; }
    location = /privacy { proxy_pass http://127.0.0.1:3020; include /etc/nginx/proxy_params; }
    location /admin/    { proxy_pass http://127.0.0.1:3020; include /etc/nginx/proxy_params; }
    location /          { return 404; }
}
