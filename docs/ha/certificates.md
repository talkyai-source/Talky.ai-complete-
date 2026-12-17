# Renew the API certificate on both application servers

The TCP load balancer can send an HTTP challenge to either server.
Use DNS-01 so each server can renew independently. Work on one server at a
time. Leave the existing single-server renewal configuration alone.

| Owner supplies | Where it goes |
| --- | --- |
| API hostname and ACME contact address | Replace the examples below |
| DNS plugin and permission to edit the challenge record | Install the matching Certbot plugin on each server. Limit access to the challenge zone where supported. |
| Provider access file | Place it outside the repository at `/etc/letsencrypt/dns.ini`, owned by root with mode 0600, on each server. |

## On each application server

1. Confirm the hostname matches the rendered nginx site. Run `certbot plugins`
   and replace PROVIDER and the credentials option below with the installed
   plugin's documented names. Follow that plugin's file format and propagation
   delay guidance. Use a root shell. Check `certbot certificates` first to avoid
   replacing an unrelated lineage.
2. Test issuance against staging using a dry run. If it succeeds, issue the
   live certificate. A dry run does not save a staging certificate.

   ```sh
   set -- certonly --non-interactive --agree-tos --email ops@example.com \
     --cert-name api.example.com -d api.example.com \
     --dns-PROVIDER --dns-PROVIDER-credentials /etc/letsencrypt/dns.ini
   certbot "$@" --dry-run && certbot "$@"
   ```

3. Confirm the live files exist before enabling the rendered site. From the
   checkout root, install the deploy hook, test the initial reload, and
   exercise renewal. Stop on any error. The hook runs only after successful
   issuance during real renewals. The last command also exercises it during a
   dry run using the active certificate.

   ```sh
   src=backend/deploy/infra/letsencrypt
   hook=/etc/letsencrypt/renewal-hooks/deploy/reload-nginx
   install -D -o root -g root -m 0755 "$src/reload-nginx-hook.sh" "$hook" &&
     "$hook" &&
     certbot renew --cert-name api.example.com --dry-run --run-deploy-hooks
   ```

4. Check the Certbot log for hook failures. If the configuration test failed,
   correct the configuration and repeat the hook. If reload failed, inspect
   the nginx service log and confirm the active certificate after retrying.
   Verify the installed renewal timer or cron job on each host. Stagger the
   jobs so they do not overwrite each other's DNS challenges.
5. Run this on **both** hosts and compare the output.

   ```sh
   sh backend/deploy/infra/letsencrypt/check-cert-pair.sh --min-days 14 \
     /etc/letsencrypt/live/api.example.com/fullchain.pem
   ```

   Both must cover the API hostname and meet the lifetime threshold. Separate
   issuances normally have different fingerprints and may expire on different
   dates. This checks files on disk. Verify the certificate served by each
   nginx instance separately using the API hostname for SNI.

An outside uptime check sees whichever certificate the load balancer selects.
Set `TALKY_MONITOR_CERTIFICATE_PATHS=/etc/letsencrypt/live/api.example.com/fullchain.pem`
in each local health watch environment and confirm the service can read
the public certificate. Keep private files restricted.

See the [Certbot user guide](https://eff-certbot.readthedocs.io/en/stable/using.html)
for DNS plugins and renewal hooks.
